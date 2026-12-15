//! The function: the module's blocks in structured order, each instruction
//! as SPIR-V.
//!
//! Integer and float instructions keep LLVM's meaning exactly where it is
//! defined. Where LLVM leaves a result undefined, the result is D3D's where
//! D3D defines it: a shift by the width or more shifts by the amount's low
//! bits (as D3D's shifts and the hardware do), and a float converted to an
//! integer saturates and takes NaN to 0 (D3D's `ftoi` and `ftou`). Every
//! float addition, subtraction, multiplication and division is
//! `NoContraction`: the module carries no fast-math flags, which in DXIL
//! makes every one of them precise, so a driver may not fuse them there
//! either.
//!
//! Some values are no SPIR-V values: handles, element pointers into group
//! memory and the constant tables, and ray queries. Those are made again
//! where they are used, from their operands, so they need not dominate
//! their uses. A value whose definition stops dominating a use once the
//! structurisation put blocks on edges is kept in a function variable: it
//! is stored where it is made and loaded where it is used, which gives the
//! use the value last made, as SSA did.

use std::collections::{HashMap, HashSet};

use spirv::{Capability, Decoration, GlslStd450Op, MemoryAccess, Op as SpvOp, StorageClass};

use super::super::{Bin, Cast, Const, Module, Op, Rmw, Ty, TypeDef, V, pred};
use super::builder::{Builder, Id, Type, inst};
use super::interface::Interface;
use super::resources::Resources;
use super::structure::{Cfg, Dom, Exit, Merge, PhiKind, Test, Val};
use super::{SpirvOptions, refuse};
use crate::ShaderError;
use crate::emit::shader::Shader;

type R<T> = Result<T, ShaderError>;

/// The intrinsics read by opcode whose results are no SPIR-V values: they
/// are made again at each use.
pub(super) const ANNOTATE_HANDLE: i64 = 216;
pub(super) const HANDLE_FROM_BINDING: i64 = 217;
pub(super) const HANDLE_FROM_HEAP: i64 = 218;
pub(super) const ALLOCATE_RAY_QUERY: i64 = 178;

/// Writes the finished shader `s` (its module cleaned up and given single
/// latches) as SPIR-V words, with `options`.
pub(crate) fn write(s: &Shader, options: &SpirvOptions) -> R<Vec<u32>> {
    let mut cfg = Cfg::of(&s.m);
    cfg.structure()?;
    let dom = cfg.dom();
    let mut w = Writer::new(s, options, cfg, dom)?;
    w.function()?;
    w.finish()
}

/// The words of the block being written, and its label.
struct Segment {
    words: Vec<u32>,
}

pub(super) struct Writer<'a> {
    pub b: Builder,
    pub m: &'a Module,
    pub s: &'a Shader,
    pub options: &'a SpirvOptions,
    pub cfg: Cfg,
    pub dom: Dom,
    /// The label of each node's first block, and of its last (a node splits
    /// where an instruction needs a branch of its own, a discard).
    labels: Vec<(Id, Id)>,
    /// The result id of each module instruction that is a SPIR-V value.
    ids: Vec<Option<Id>>,
    /// The node of each module instruction.
    home: Vec<usize>,
    /// The ids of the structurisation's phis.
    syn: HashMap<u32, Id>,
    /// Values kept in function variables: the variable.
    demoted: HashMap<u32, Id>,
    /// Loads of kept values, by node: the id, and whether it is written yet.
    loads: HashMap<(usize, u32), (Id, bool)>,
    /// Values made again per node (handles, element pointers, images).
    pub memo: HashMap<(usize, V, u32), Id>,
    /// Function variables (first in the entry block).
    locals: Vec<u32>,
    /// The node being written.
    pub cur: usize,
    /// Splits of the node still to come.
    splits_left: usize,
    seg: Segment,
    /// Finished blocks.
    out: Vec<u32>,
    pub function_id: Id,
    pub io: Interface,
    pub res: Resources,
    /// The GLSL.std.450 instruction set.
    pub glsl: Id,
}

impl<'a> Writer<'a> {
    fn new(s: &'a Shader, options: &'a SpirvOptions, cfg: Cfg, dom: Dom) -> R<Self> {
        let mut b = Builder::new();
        let glsl = b.glsl();
        let function_id = b.id();
        let n = cfg.nodes.len();
        let m = &s.m;
        let mut home = vec![usize::MAX; m.insts.len()];
        for (node, nd) in cfg.nodes.iter().enumerate() {
            if let Some(block) = nd.block {
                let blk = &m.blocks[block];
                for &i in blk.phis.iter().chain(&blk.body) {
                    home[i as usize] = node;
                }
            }
        }
        let io = Interface::new(s, options)?;
        let res = Resources::new(s)?;
        let mut w = Writer {
            b,
            m,
            s,
            options,
            cfg,
            dom,
            labels: Vec::with_capacity(n),
            ids: vec![None; m.insts.len()],
            home,
            syn: HashMap::new(),
            demoted: HashMap::new(),
            loads: HashMap::new(),
            memo: HashMap::new(),
            locals: Vec::new(),
            cur: 0,
            splits_left: 0,
            seg: Segment { words: Vec::new() },
            out: Vec::new(),
            function_id,
            io,
            res,
            glsl,
        };
        for node in 0..n {
            let first = w.b.id();
            let last = if w.splits(node) > 0 { w.b.id() } else { first };
            w.labels.push((first, last));
        }
        Ok(w)
    }

    /// How many instructions of node `node` need a branch inside the node:
    /// discards on a condition the code computes.
    fn splits(&self, node: usize) -> usize {
        let Some(block) = self.cfg.nodes[node].block else {
            return 0;
        };
        self.m.blocks[block]
            .body
            .iter()
            .filter(|&&i| {
                matches!(&self.m.insts[i as usize].op, Op::Call(_, args)
                    if self.m.int_value(args[0]) == Some(82)
                        && self.m.int_value(args[1]).is_none())
            })
            .count()
    }

    /// The opcode of a `dx.op` call.
    pub fn opcode(&self, i: u32) -> Option<i64> {
        match &self.m.insts[i as usize].op {
            Op::Call(f, args) if self.m.funcs[*f as usize].name.starts_with("dx.op.") => {
                self.m.int_value(*args.first()?)
            }
            _ => None,
        }
    }

    /// Whether instruction `i` is made again where it is used.
    fn virtual_inst(&self, i: u32) -> bool {
        match &self.m.insts[i as usize].op {
            Op::Gep(..) => true,
            Op::Call(..) => matches!(
                self.opcode(i),
                Some(ANNOTATE_HANDLE | HANDLE_FROM_BINDING | HANDLE_FROM_HEAP | ALLOCATE_RAY_QUERY)
            ),
            _ => false,
        }
    }

    fn function(&mut self) -> R<()> {
        // Result ids.
        for (k, ins) in self.m.insts.iter().enumerate() {
            let i = k as u32;
            if self.home[k] == usize::MAX || self.virtual_inst(i) {
                continue;
            }
            if !matches!(self.m.types[ins.ty.0 as usize], TypeDef::Void) {
                self.ids[k] = Some(self.b.id());
            }
        }
        for node in &self.cfg.nodes {
            for phi in &node.phis {
                if !matches!(phi.kind, PhiKind::Orig(_)) {
                    let id = self.b.id();
                    self.syn.insert(phi.id, id);
                }
            }
        }
        self.demote()?;
        let order = self.order();
        let void = self.b.void();
        let fty = self.b.ty(Type::Function(void, Vec::new()));
        let mut head = Vec::new();
        inst(
            &mut head,
            SpvOp::Function,
            &[void, self.function_id, 0, fty],
        );
        for node in order {
            self.node(node)?;
        }
        // The function variables go first in the entry block, after its label.
        let mut words = head;
        let entry_label = self.out[1];
        debug_assert_eq!(self.out[0] & 0xffff, SpvOp::Label as u32);
        words.extend_from_slice(&self.out[..2]);
        words.extend_from_slice(&self.locals);
        words.extend_from_slice(&self.out[2..]);
        let _ = entry_label;
        inst(&mut words, SpvOp::FunctionEnd, &[]);
        self.b.function(&words);
        Ok(())
    }

    /// The nodes in the order SPIR-V wants: reverse postorder over the
    /// branches and the merge and continue edges, each construct's blocks
    /// before its continue target and its merge block.
    fn order(&self) -> Vec<usize> {
        let n = self.cfg.nodes.len();
        let succs = |b: usize| -> Vec<usize> {
            let nd = &self.cfg.nodes[b];
            let mut out = Vec::new();
            match nd.merge {
                Merge::Loop(m, c) => out.extend([m, c]),
                Merge::Selection(m) => out.push(m),
                Merge::None => {}
            }
            out.extend(nd.exit.succs().into_iter().rev());
            out
        };
        let mut seen = vec![false; n];
        let mut post = Vec::with_capacity(n);
        let mut stack = vec![(0usize, succs(0), 0usize)];
        seen[0] = true;
        while let Some((b, s, k)) = stack.last_mut() {
            if let Some(&next) = s.get(*k) {
                *k += 1;
                if !seen[next] {
                    seen[next] = true;
                    let ss = succs(next);
                    stack.push((next, ss, 0));
                }
            } else {
                post.push(*b);
                stack.pop();
            }
        }
        post.reverse();
        post
    }

    /// Finds the values whose definitions no longer dominate a use, and
    /// gives each a function variable.
    fn demote(&mut self) -> R<()> {
        let mut uses: Vec<(V, usize)> = Vec::new();
        for (node, nd) in self.cfg.nodes.iter().enumerate() {
            if !self.dom.reached(node) {
                continue;
            }
            if let Some(block) = nd.block {
                for &i in &self.m.blocks[block].body {
                    if self.virtual_inst(i) {
                        continue;
                    }
                    super::super::for_each_operand(&self.m.insts[i as usize].op, |v| {
                        uses.push((v, node))
                    });
                }
            }
            if let Exit::Cond(Test::Value(c), ..) = nd.exit {
                uses.push((c, node));
            }
            for phi in &nd.phis {
                for &(v, from) in &phi.incoming {
                    if let Val::Orig(v) = v {
                        uses.push((v, from));
                    }
                }
            }
        }
        // A use of a value made again is a use of its operands.
        let mut k = 0;
        while k < uses.len() {
            let (v, node) = uses[k];
            if let V::Inst(i) = v
                && self.virtual_inst(i)
            {
                super::super::for_each_operand(&self.m.insts[i as usize].op, |w| {
                    uses.push((w, node))
                });
            }
            k += 1;
        }
        let mut kept: HashSet<u32> = HashSet::new();
        for (v, node) in uses {
            let V::Inst(i) = v else { continue };
            if self.virtual_inst(i) {
                continue;
            }
            let home = self.home[i as usize];
            if home == usize::MAX {
                return Err(refuse("a value of a block no path reaches"));
            }
            if home != node && !self.dom.dominates(home, node) {
                kept.insert(i);
            }
        }
        let mut kept: Vec<u32> = kept.into_iter().collect();
        kept.sort_unstable();
        for i in kept {
            let ty = self.ty(self.m.insts[i as usize].ty)?;
            let p = self.b.pointer(StorageClass::Function, ty);
            let var = self.b.id();
            inst(
                &mut self.locals,
                SpvOp::Variable,
                &[p, var, StorageClass::Function as u32],
            );
            self.demoted.insert(i, var);
        }
        Ok(())
    }

    /// A function variable of `ty` (a ray query, say).
    pub fn local(&mut self, ty: Id) -> Id {
        let p = self.b.pointer(StorageClass::Function, ty);
        let var = self.b.id();
        inst(
            &mut self.locals,
            SpvOp::Variable,
            &[p, var, StorageClass::Function as u32],
        );
        var
    }

    fn node(&mut self, node: usize) -> R<()> {
        self.cur = node;
        let (first, _) = self.labels[node];
        #[cfg(test)]
        self.b.name(first, &format!("n{node}"));
        self.seg.words.clear();
        inst(&mut self.seg.words, SpvOp::Label, &[first]);
        // Phis.
        let preds = self.dom.preds[node].clone();
        let phis = self.cfg.nodes[node].phis.clone();
        for phi in &phis {
            let (ty, id) = match phi.kind {
                PhiKind::Orig(V::Inst(p)) => {
                    let ty = self.ty(self.m.insts[p as usize].ty)?;
                    (ty, self.ids[p as usize])
                }
                PhiKind::Orig(_) => return Err(refuse("a phi that is no instruction")),
                PhiKind::Forward(t) => (self.ty(t)?, self.syn.get(&phi.id).copied()),
                PhiKind::Selector => (self.b.u32(), self.syn.get(&phi.id).copied()),
            };
            let Some(id) = id else { continue };
            let mut ops = vec![ty, id];
            for &p in &preds {
                let v = phi
                    .incoming
                    .iter()
                    .find(|x| x.1 == p)
                    .map_or(Val::Undef, |x| x.0);
                let operand = self.edge_value(v, ty, p)?;
                ops.extend([operand, self.labels[p].1]);
            }
            if preds.is_empty() {
                // (a block no path reaches keeps no phi)
                continue;
            }
            inst(&mut self.seg.words, SpvOp::Phi, &ops);
        }
        for phi in &phis {
            if let PhiKind::Orig(V::Inst(p)) = phi.kind {
                self.store_kept(p);
            }
        }
        self.splits_left = self.splits(node);
        let mut merge = self.cfg.nodes[node].merge;
        if let Merge::Loop(m, c) = merge
            && self.splits_left > 0
        {
            // A loop header the node's own branches would split: the header
            // block is the phis alone, so the back edge reaches the block
            // that declares the loop.
            let body = self.b.id();
            let ops = [self.labels[m].0, self.labels[c].0, 0];
            inst(&mut self.seg.words, SpvOp::LoopMerge, &ops);
            self.start_block(body);
            merge = Merge::None;
        }
        if let Some(block) = self.cfg.nodes[node].block {
            let body = self.m.blocks[block].body.clone();
            for i in body {
                if self.virtual_inst(i) {
                    continue;
                }
                self.instruction(i)?;
                self.store_kept(i);
            }
        }
        // The values the successors' phis take from here.
        let exit = self.cfg.nodes[node].exit;
        for s in exit.succs() {
            for phi in self.cfg.nodes[s].phis.clone() {
                if let Some(&(Val::Orig(v), _)) = phi.incoming.iter().find(|x| x.1 == node)
                    && let V::Inst(i) = v
                    && self.demoted.contains_key(&i)
                    && self.home[i as usize] != node
                {
                    self.load_kept(node, i, true)?;
                }
            }
        }
        // Loads asked for by phis written before this node.
        let pending: Vec<(u32, Id)> = self
            .loads
            .iter()
            .filter(|((n, _), (_, done))| *n == node && !done)
            .map(|((_, i), (id, _))| (*i, *id))
            .collect();
        for (i, _) in pending {
            self.load_kept(node, i, true)?;
        }
        // The branch's condition, before the merge instruction (which must
        // come right before the branch).
        let cond = match exit {
            Exit::Cond(_, t, f) if t == f => None,
            Exit::Cond(Test::Value(c), ..) => Some(self.val(c)?),
            Exit::Cond(Test::Selector(sel, k), ..) => {
                let s = self.syn[&sel];
                let k = self.b.uint(k);
                let bool_t = self.b.bool();
                Some(self.emit(SpvOp::IEqual, bool_t, &[s, k]))
            }
            _ => None,
        };
        match merge {
            Merge::Loop(m, c) => {
                let ops = [self.labels[m].0, self.labels[c].0, 0];
                inst(&mut self.seg.words, SpvOp::LoopMerge, &ops);
            }
            Merge::Selection(m) => {
                let ops = [self.labels[m].0, 0];
                inst(&mut self.seg.words, SpvOp::SelectionMerge, &ops);
            }
            Merge::None => {}
        }
        match exit {
            Exit::Br(t) => {
                let l = self.labels[t].0;
                inst(&mut self.seg.words, SpvOp::Branch, &[l]);
            }
            Exit::Cond(_, t, f) if t == f => {
                let l = self.labels[t].0;
                inst(&mut self.seg.words, SpvOp::Branch, &[l]);
            }
            Exit::Cond(_, t, f) => {
                let c = cond.ok_or(refuse("a branch without its condition"))?;
                let (lt, lf) = (self.labels[t].0, self.labels[f].0);
                inst(&mut self.seg.words, SpvOp::BranchConditional, &[c, lt, lf]);
            }
            Exit::Ret => inst(&mut self.seg.words, SpvOp::Return, &[]),
            Exit::Unreachable => inst(&mut self.seg.words, SpvOp::Unreachable, &[]),
        }
        let words = std::mem::take(&mut self.seg.words);
        self.out.extend(words);
        Ok(())
    }

    /// Ends the block being written with a conditional branch to a new
    /// block (`then`) and from there on to the rest of the node, and starts
    /// `then`; returns the label the rest begins with, which the caller
    /// starts with [`Self::start_block`] once `then` is written.
    pub fn branch_if(&mut self, cond: Id) -> (Id, Id) {
        let then = self.b.id();
        // The rest: the node's last label after its last split.
        self.splits_left = self.splits_left.saturating_sub(1);
        let rest = if self.splits_left == 0 {
            self.labels[self.cur].1
        } else {
            self.b.id()
        };
        inst(&mut self.seg.words, SpvOp::SelectionMerge, &[rest, 0]);
        inst(
            &mut self.seg.words,
            SpvOp::BranchConditional,
            &[cond, then, rest],
        );
        let words = std::mem::take(&mut self.seg.words);
        self.out.extend(words);
        inst(&mut self.seg.words, SpvOp::Label, &[then]);
        (then, rest)
    }

    /// Ends the block being written with a branch to `label` and starts the
    /// block `label`.
    pub fn start_block(&mut self, label: Id) {
        inst(&mut self.seg.words, SpvOp::Branch, &[label]);
        let words = std::mem::take(&mut self.seg.words);
        self.out.extend(words);
        inst(&mut self.seg.words, SpvOp::Label, &[label]);
    }

    /// The operand a phi of `node`'s successor takes over the edge from
    /// `pred`: a kept value is loaded at the end of `pred`.
    fn edge_value(&mut self, v: Val, ty: Id, pred: usize) -> R<Id> {
        Ok(match v {
            Val::Undef => self.b.undef(ty),
            Val::Const(k) => self.b.uint(k),
            Val::Syn(id) => *self.syn.get(&id).ok_or(refuse("a phi of no block"))?,
            Val::Orig(V::Inst(i))
                if self.demoted.contains_key(&i) && self.home[i as usize] != pred =>
            {
                self.load_kept(pred, i, false)?
            }
            Val::Orig(V::Inst(i)) if self.virtual_inst(i) => {
                return Err(refuse("a handle or a pointer joined by a phi"));
            }
            Val::Orig(v) => self.value_id(v)?,
        })
    }

    /// The id a load of kept value `i` has in `node`; written now when
    /// `now` (and `node` is being written).
    fn load_kept(&mut self, node: usize, i: u32, now: bool) -> R<Id> {
        let (id, done) = match self.loads.get(&(node, i)) {
            Some(&x) => x,
            None => {
                let id = self.b.id();
                self.loads.insert((node, i), (id, false));
                (id, false)
            }
        };
        if now && !done {
            let ty = self.ty(self.m.insts[i as usize].ty)?;
            let var = self.demoted[&i];
            inst(&mut self.seg.words, SpvOp::Load, &[ty, id, var]);
            self.loads.insert((node, i), (id, true));
        }
        Ok(id)
    }

    /// Stores kept value `i` right after it is made.
    fn store_kept(&mut self, i: u32) {
        if let (Some(&var), Some(id)) = (self.demoted.get(&i), self.ids[i as usize]) {
            inst(&mut self.seg.words, SpvOp::Store, &[var, id]);
        }
    }

    /// Appends an instruction with a result of type `ty`; its id.
    pub fn emit(&mut self, op: SpvOp, ty: Id, operands: &[u32]) -> Id {
        let id = self.b.id();
        self.emit_to(op, ty, id, operands);
        id
    }

    /// Appends an instruction with result `id` of type `ty`.
    pub fn emit_to(&mut self, op: SpvOp, ty: Id, id: Id, operands: &[u32]) {
        let mut ops = Vec::with_capacity(2 + operands.len());
        ops.extend([ty, id]);
        ops.extend_from_slice(operands);
        inst(&mut self.seg.words, op, &ops);
    }

    /// Appends an instruction without a result.
    pub fn emit_void(&mut self, op: SpvOp, operands: &[u32]) {
        inst(&mut self.seg.words, op, operands);
    }

    /// A GLSL.std.450 instruction.
    pub fn ext(&mut self, ty: Id, op: GlslStd450Op, args: &[Id]) -> Id {
        let mut ops = vec![self.glsl, op as u32];
        ops.extend_from_slice(args);
        self.emit(SpvOp::ExtInst, ty, &ops)
    }

    /// The SPIR-V type of module type `t`.
    pub fn ty(&mut self, t: Ty) -> R<Id> {
        Ok(match &self.m.types[t.0 as usize] {
            TypeDef::Void => self.b.void(),
            TypeDef::Int(1) => self.b.bool(),
            TypeDef::Int(32) => self.b.u32(),
            TypeDef::Int(64) => {
                self.b.capability(Capability::Int64);
                self.b.ty(Type::Int(64, false))
            }
            TypeDef::Int(_) => return Err(refuse("an integer of another width than 1, 32 or 64")),
            TypeDef::Float => self.b.f32(),
            TypeDef::Double => {
                self.b.capability(Capability::Float64);
                self.b.ty(Type::Float(64))
            }
            TypeDef::Struct(_, fields) => {
                let fields = fields.clone();
                let mut members = Vec::with_capacity(fields.len());
                for f in fields {
                    members.push(self.ty(f)?);
                }
                self.b.ty(Type::Struct(members, None))
            }
            TypeDef::Array(n, e) => {
                let (n, e) = (*n, *e);
                let e = self.ty(e)?;
                self.b.ty(Type::Array(e, n.max(1), None))
            }
            // (upstream's vector type names promoted views' elements in DXIL metadata, never a
            // value; a SPIR-V translation promotes nothing, but a vector is one all the same)
            TypeDef::Vector(n, e) => {
                let (n, e) = (*n, *e);
                let e = self.ty(e)?;
                self.b.vector(e, n)
            }
            TypeDef::Ptr(..) | TypeDef::Func(..) => {
                return Err(refuse("a pointer or a function as a value"));
            }
        })
    }

    /// The constant `c` of the module.
    fn constant(&mut self, c: u32) -> R<Id> {
        let (ty, value) = self.m.consts[c as usize].clone();
        let t = self.ty(ty)?;
        Ok(match (&self.m.types[ty.0 as usize], value) {
            (_, Const::Undef) => self.b.undef(t),
            (TypeDef::Int(1), Const::Int(v)) => self.b.constant_bool(v != 0),
            (TypeDef::Int(32), Const::Int(v)) => self.b.constant_u32(t, v as u32),
            (TypeDef::Int(64), Const::Int(v)) => self.b.constant_u64(t, v as u64),
            (TypeDef::Float, Const::Float(bits)) => self.b.constant_u32(t, bits),
            (_, Const::Aggregate(parts)) => {
                let mut ids = Vec::with_capacity(parts.len());
                for p in parts {
                    ids.push(self.constant(p)?);
                }
                self.b.composite(t, ids)
            }
            _ => return Err(refuse("a constant of no SPIR-V form")),
        })
    }

    /// The id of value `v` without loading a kept value.
    fn value_id(&mut self, v: V) -> R<Id> {
        match v {
            V::Const(c) => self.constant(c),
            V::Inst(i) => self.ids[i as usize].ok_or(refuse("a value with no SPIR-V form")),
            V::Global(_) | V::Func(_) => Err(refuse("a global as a value")),
        }
    }

    /// Value `v` where the node being written uses it.
    pub fn val(&mut self, v: V) -> R<Id> {
        if let V::Inst(i) = v {
            if self.virtual_inst(i) {
                return Err(refuse("a handle or a pointer used as a value"));
            }
            if self.demoted.contains_key(&i) && self.home[i as usize] != self.cur {
                return self.load_kept(self.cur, i, true);
            }
        }
        self.value_id(v)
    }

    /// The SPIR-V type of value `v`.
    pub fn ty_of(&mut self, v: V) -> R<Id> {
        let t = self.m.type_of(v);
        self.ty(t)
    }

    /// The module type of `v`.
    pub fn def_of(&self, v: V) -> &TypeDef {
        &self.m.types[self.m.type_of(v).0 as usize]
    }

    fn instruction(&mut self, i: u32) -> R<()> {
        let ins = &self.m.insts[i as usize];
        let ty = ins.ty;
        let op = ins.op.clone();
        let id = self.ids[i as usize];
        let result = |_: &Self| id.ok_or(refuse("a result with no id")).map(|id| (id, ()));
        match op {
            Op::Bin(op, a, c) => {
                let (id, _) = result(self)?;
                self.bin(id, ty, op, a, c)?;
            }
            Op::Cast(op, v) => {
                let (id, _) = result(self)?;
                self.cast(id, ty, op, v)?;
            }
            Op::Cmp(p, a, c) => {
                let (id, _) = result(self)?;
                self.cmp(id, p, a, c)?;
            }
            Op::Select(c, t, f) => {
                let (id, _) = result(self)?;
                let (t_ty, c, t, f) = (self.ty(ty)?, self.val(c)?, self.val(t)?, self.val(f)?);
                self.emit_to(SpvOp::Select, t_ty, id, &[c, t, f]);
            }
            Op::Extract(a, k) => {
                let (id, _) = result(self)?;
                let (t, a) = (self.ty(ty)?, self.val(a)?);
                self.emit_to(SpvOp::CompositeExtract, t, id, &[a, k]);
            }
            Op::Phi(_) => return Err(refuse("a phi inside a block")),
            Op::Gep(..) => {}
            Op::Load(p) => {
                let (id, _) = result(self)?;
                let t = self.ty(ty)?;
                let p = self.pointer(p)?;
                self.emit_to(SpvOp::Load, t, id, &[p]);
            }
            Op::Store(p, v) => {
                let p = self.pointer(p)?;
                let v = self.val(v)?;
                self.emit_void(SpvOp::Store, &[p, v]);
            }
            Op::AtomicRmw(op, p, v) => {
                let (id, _) = result(self)?;
                let t = self.ty(ty)?;
                let (scope, sem) = self.pointer_scope(p)?;
                let p = self.pointer(p)?;
                let v = self.val(v)?;
                let op = match op {
                    Rmw::Xchg => SpvOp::AtomicExchange,
                    Rmw::Add => SpvOp::AtomicIAdd,
                    Rmw::Sub => SpvOp::AtomicISub,
                    Rmw::And => SpvOp::AtomicAnd,
                    Rmw::Or => SpvOp::AtomicOr,
                    Rmw::Xor => SpvOp::AtomicXor,
                    Rmw::Max => SpvOp::AtomicSMax,
                    Rmw::Min => SpvOp::AtomicSMin,
                    Rmw::UMax => SpvOp::AtomicUMax,
                    Rmw::UMin => SpvOp::AtomicUMin,
                };
                self.emit_to(op, t, id, &[p, scope, sem, v]);
            }
            Op::CmpXchg(p, expected, new) => {
                let (id, _) = result(self)?;
                let pair = self.ty(ty)?;
                let t = self.ty_of(new)?;
                let (scope, sem) = self.pointer_scope(p)?;
                let p = self.pointer(p)?;
                let (e, n) = (self.val(expected)?, self.val(new)?);
                let old = self.emit(SpvOp::AtomicCompareExchange, t, &[p, scope, sem, sem, n, e]);
                let bool_t = self.b.bool();
                let same = self.emit(SpvOp::IEqual, bool_t, &[old, e]);
                self.emit_to(SpvOp::CompositeConstruct, pair, id, &[old, same]);
            }
            Op::Call(_, ref args) => {
                super::intrinsics::call(self, i, id, ty, args)?;
            }
        }
        Ok(())
    }

    fn bin(&mut self, id: Id, ty: Ty, op: Bin, a: V, c: V) -> R<()> {
        let t = self.ty(ty)?;
        let def = self.m.types[ty.0 as usize].clone();
        let (x, y) = (self.val(a)?, self.val(c)?);
        match def {
            TypeDef::Int(1) => {
                let op = match op {
                    Bin::And | Bin::Mul | Bin::ExactMul => SpvOp::LogicalAnd,
                    Bin::Or => SpvOp::LogicalOr,
                    Bin::Xor | Bin::Add | Bin::ExactAdd | Bin::Sub => SpvOp::LogicalNotEqual,
                    _ => return Err(refuse("a boolean operation of no SPIR-V form")),
                };
                self.emit_to(op, t, id, &[x, y]);
            }
            TypeDef::Int(width) => {
                let spv = match op {
                    Bin::Add | Bin::ExactAdd => SpvOp::IAdd,
                    Bin::Sub => SpvOp::ISub,
                    Bin::Mul | Bin::ExactMul => SpvOp::IMul,
                    Bin::UDiv => SpvOp::UDiv,
                    Bin::SDiv => SpvOp::SDiv,
                    Bin::URem => SpvOp::UMod,
                    Bin::Shl => SpvOp::ShiftLeftLogical,
                    Bin::LShr => SpvOp::ShiftRightLogical,
                    Bin::AShr => SpvOp::ShiftRightArithmetic,
                    Bin::And => SpvOp::BitwiseAnd,
                    Bin::Or => SpvOp::BitwiseOr,
                    Bin::Xor => SpvOp::BitwiseXor,
                };
                let y = if matches!(op, Bin::Shl | Bin::LShr | Bin::AShr)
                    && !self
                        .m
                        .int_value(c)
                        .is_some_and(|k| (0..i64::from(width)).contains(&k))
                {
                    // (a shift by the width or more: by its low bits, as D3D)
                    let mask = if width == 64 {
                        self.b.constant_u64(t, 63)
                    } else {
                        self.b.constant_u32(t, width - 1)
                    };
                    self.emit(SpvOp::BitwiseAnd, t, &[y, mask])
                } else {
                    y
                };
                self.emit_to(spv, t, id, &[x, y]);
            }
            TypeDef::Float | TypeDef::Double => {
                let spv = match op {
                    // (`Exact*`: never fused; every float operation here is `NoContraction`)
                    Bin::Add | Bin::ExactAdd => SpvOp::FAdd,
                    Bin::Sub => SpvOp::FSub,
                    Bin::Mul | Bin::ExactMul => SpvOp::FMul,
                    Bin::SDiv => SpvOp::FDiv,
                    _ => return Err(refuse("a float operation of no SPIR-V form")),
                };
                self.emit_to(spv, t, id, &[x, y]);
                self.b.decorate(id, Decoration::NoContraction, &[]);
            }
            _ => return Err(refuse("an operation on an aggregate")),
        }
        Ok(())
    }

    fn cast(&mut self, id: Id, ty: Ty, op: Cast, v: V) -> R<()> {
        let to = self.ty(ty)?;
        let to_def = self.m.types[ty.0 as usize].clone();
        let from_def = self.def_of(v).clone();
        let x = self.val(v)?;
        let bits = |d: &TypeDef| match d {
            TypeDef::Int(w) => *w,
            TypeDef::Float => 32,
            TypeDef::Double => 64,
            _ => 0,
        };
        match op {
            Cast::Bitcast => {
                if from_def == to_def {
                    self.emit_to(SpvOp::CopyObject, to, id, &[x]);
                } else {
                    self.emit_to(SpvOp::Bitcast, to, id, &[x]);
                }
            }
            Cast::Trunc => match to_def {
                TypeDef::Int(1) => {
                    let ft = self.ty_of(v)?;
                    let (one, zero) = self.int_pair(ft, &from_def, 1, 0);
                    let low = self.emit(SpvOp::BitwiseAnd, ft, &[x, one]);
                    self.emit_to(SpvOp::INotEqual, to, id, &[low, zero]);
                }
                TypeDef::Int(32) if bits(&from_def) == 64 => {
                    self.emit_to(SpvOp::UConvert, to, id, &[x]);
                }
                _ => return Err(refuse("a truncation of no SPIR-V form")),
            },
            Cast::ZExt | Cast::SExt => match from_def {
                TypeDef::Int(1) => {
                    let all = if op == Cast::SExt { u64::MAX } else { 1 };
                    let (one, zero) = self.int_pair(to, &to_def, all, 0);
                    self.emit_to(SpvOp::Select, to, id, &[x, one, zero]);
                }
                TypeDef::Int(32) if bits(&to_def) == 64 => {
                    let op = if op == Cast::SExt {
                        SpvOp::SConvert
                    } else {
                        SpvOp::UConvert
                    };
                    self.emit_to(op, to, id, &[x]);
                }
                _ => return Err(refuse("an extension of no SPIR-V form")),
            },
            Cast::UiToFp | Cast::SiToFp => match from_def {
                TypeDef::Int(1) => {
                    let one = if op == Cast::SiToFp { -1.0f64 } else { 1.0 };
                    let (one, zero) = self.float_pair(to, &to_def, one, 0.0)?;
                    self.emit_to(SpvOp::Select, to, id, &[x, one, zero]);
                }
                TypeDef::Int(_) => {
                    let op = if op == Cast::SiToFp {
                        SpvOp::ConvertSToF
                    } else {
                        SpvOp::ConvertUToF
                    };
                    self.emit_to(op, to, id, &[x]);
                }
                _ => return Err(refuse("a conversion to float of no SPIR-V form")),
            },
            Cast::FpToUi | Cast::FpToSi => {
                // D3D's `ftou` and `ftoi`: NaN to 0, saturating.
                if from_def != TypeDef::Float || to_def != TypeDef::Int(32) {
                    return Err(refuse("a float conversion of another width than 32 bits"));
                }
                let f = self.b.f32();
                let bool_t = self.b.bool();
                let signed = op == Cast::FpToSi;
                let (lo, hi, top) = if signed {
                    (-2147483648.0f32, 2147483520.0f32, 2147483648.0f32)
                } else {
                    (0.0, 4294967040.0, 4294967296.0)
                };
                let (lo, hi, top) = (
                    self.b.float_bits(lo.to_bits()),
                    self.b.float_bits(hi.to_bits()),
                    self.b.float_bits(top.to_bits()),
                );
                let clamped = self.ext(f, GlslStd450Op::NClamp, &[x, lo, hi]);
                let conv = if signed {
                    SpvOp::ConvertFToS
                } else {
                    SpvOp::ConvertFToU
                };
                let n = self.emit(conv, to, &[clamped]);
                let over = self.emit(SpvOp::FOrdGreaterThanEqual, bool_t, &[x, top]);
                let max = self.b.uint(if signed { i32::MAX as u32 } else { u32::MAX });
                let n = self.emit(SpvOp::Select, to, &[over, max, n]);
                if signed {
                    let nan = self.emit(SpvOp::IsNan, bool_t, &[x]);
                    let zero = self.b.uint(0);
                    self.emit_to(SpvOp::Select, to, id, &[nan, zero, n]);
                } else {
                    self.emit_to(SpvOp::CopyObject, to, id, &[n]);
                }
            }
        }
        Ok(())
    }

    /// Two integer constants of type `t` (`def`).
    fn int_pair(&mut self, t: Id, def: &TypeDef, a: u64, c: u64) -> (Id, Id) {
        if matches!(def, TypeDef::Int(64)) {
            (self.b.constant_u64(t, a), self.b.constant_u64(t, c))
        } else {
            (
                self.b.constant_u32(t, a as u32),
                self.b.constant_u32(t, c as u32),
            )
        }
    }

    /// Two float constants of type `t` (`def`).
    fn float_pair(&mut self, t: Id, def: &TypeDef, a: f64, c: f64) -> R<(Id, Id)> {
        Ok(match def {
            TypeDef::Float => (
                self.b.constant_u32(t, (a as f32).to_bits()),
                self.b.constant_u32(t, (c as f32).to_bits()),
            ),
            TypeDef::Double => (
                self.b.constant_u64(t, a.to_bits()),
                self.b.constant_u64(t, c.to_bits()),
            ),
            _ => return Err(refuse("a float constant of no float type")),
        })
    }

    fn cmp(&mut self, id: Id, p: u8, a: V, c: V) -> R<()> {
        let bool_t = self.b.bool();
        let def = self.def_of(a).clone();
        let (mut x, mut y) = (self.val(a)?, self.val(c)?);
        let float = matches!(def, TypeDef::Float | TypeDef::Double);
        if def == TypeDef::Int(1) {
            match p {
                pred::EQ => {
                    self.emit_to(SpvOp::LogicalEqual, bool_t, id, &[x, y]);
                    return Ok(());
                }
                pred::NE => {
                    self.emit_to(SpvOp::LogicalNotEqual, bool_t, id, &[x, y]);
                    return Ok(());
                }
                _ => {
                    // As integers: true is 1 unsigned, -1 signed.
                    let u = self.b.u32();
                    let one = self.b.uint(if p >= pred::SGT { u32::MAX } else { 1 });
                    let zero = self.b.uint(0);
                    x = self.emit(SpvOp::Select, u, &[x, one, zero]);
                    y = self.emit(SpvOp::Select, u, &[y, one, zero]);
                }
            }
        }
        let op = match p {
            pred::OEQ => SpvOp::FOrdEqual,
            pred::OGT => SpvOp::FOrdGreaterThan,
            pred::OGE => SpvOp::FOrdGreaterThanEqual,
            pred::OLT => SpvOp::FOrdLessThan,
            pred::OLE => SpvOp::FOrdLessThanEqual,
            pred::ONE => SpvOp::FOrdNotEqual,
            pred::UEQ => SpvOp::FUnordEqual,
            pred::UGT => SpvOp::FUnordGreaterThan,
            pred::UGE => SpvOp::FUnordGreaterThanEqual,
            pred::ULT => SpvOp::FUnordLessThan,
            pred::ULE => SpvOp::FUnordLessThanEqual,
            pred::UNE => SpvOp::FUnordNotEqual,
            pred::ORD | pred::UNO => {
                // (OpOrdered and OpUnordered are the Kernel capability's)
                let na = self.emit(SpvOp::IsNan, bool_t, &[x]);
                let nb = self.emit(SpvOp::IsNan, bool_t, &[y]);
                let any = self.emit(SpvOp::LogicalOr, bool_t, &[na, nb]);
                if p == pred::UNO {
                    self.emit_to(SpvOp::CopyObject, bool_t, id, &[any]);
                } else {
                    self.emit_to(SpvOp::LogicalNot, bool_t, id, &[any]);
                }
                return Ok(());
            }
            pred::FALSE | pred::TRUE => {
                let k = self.b.constant_bool(p == pred::TRUE);
                self.emit_to(SpvOp::CopyObject, bool_t, id, &[k]);
                return Ok(());
            }
            pred::EQ => SpvOp::IEqual,
            pred::NE => SpvOp::INotEqual,
            pred::IUGT => SpvOp::UGreaterThan,
            pred::IUGE => SpvOp::UGreaterThanEqual,
            pred::IULT => SpvOp::ULessThan,
            pred::IULE => SpvOp::ULessThanEqual,
            pred::SGT => SpvOp::SGreaterThan,
            pred::SGE => SpvOp::SGreaterThanEqual,
            pred::SLT => SpvOp::SLessThan,
            pred::SLE => SpvOp::SLessThanEqual,
            _ => return Err(refuse("a comparison of no SPIR-V form")),
        };
        if float != (p < pred::EQ) {
            return Err(refuse("a comparison of the wrong kind of operands"));
        }
        self.emit_to(op, bool_t, id, &[x, y]);
        Ok(())
    }

    /// The storage class of module address space `space`.
    fn class_of(space: u32) -> R<StorageClass> {
        match space {
            3 => Ok(StorageClass::Workgroup),
            0 => Ok(StorageClass::Private),
            _ => Err(refuse("a pointer of another address space")),
        }
    }

    /// The scope and memory semantics of an atomic operation through `p`.
    fn pointer_scope(&mut self, p: V) -> R<(Id, Id)> {
        let TypeDef::Ptr(_, space) = *self.def_of(p) else {
            return Err(refuse("an atomic operation on no pointer"));
        };
        let scope = match Self::class_of(space)? {
            StorageClass::Workgroup => spirv::Scope::Workgroup,
            _ => spirv::Scope::Invocation,
        };
        Ok((self.b.uint(scope as u32), self.b.uint(0)))
    }

    /// The pointer `p` (a global or an element of one), made in the node
    /// being written.
    pub fn pointer(&mut self, p: V) -> R<Id> {
        let key = (self.cur, p, u32::MAX);
        if let Some(&id) = self.memo.get(&key) {
            return Ok(id);
        }
        let id = match p {
            V::Global(g) => self.global(g)?,
            V::Inst(i) => {
                let Op::Gep(_, base, ref idx) = self.m.insts[i as usize].op else {
                    return Err(refuse("a pointer that is no element of a global"));
                };
                let idx = idx.clone();
                if self.m.int_value(idx[0]) != Some(0) {
                    return Err(refuse("pointer arithmetic"));
                }
                let base = self.pointer(base)?;
                let TypeDef::Ptr(elem, space) =
                    self.m.types[self.m.insts[i as usize].ty.0 as usize]
                else {
                    return Err(refuse("an element pointer of no pointer type"));
                };
                let class = Self::class_of(space)?;
                let e = self.ty(elem)?;
                let pt = self.b.pointer(class, e);
                let mut ops = vec![base];
                for &k in &idx[1..] {
                    ops.push(self.val(k)?);
                }
                self.emit(SpvOp::AccessChain, pt, &ops)
            }
            _ => return Err(refuse("a pointer that is no element of a global")),
        };
        self.memo.insert(key, id);
        Ok(id)
    }

    /// The variable of global `g`, declared on first use: group memory, or
    /// a constant table.
    fn global(&mut self, g: u32) -> R<Id> {
        if let Some(&id) = self.res.globals.get(&g) {
            return Ok(id);
        }
        let (ty, space, init) = {
            let gl = &self.m.globals[g as usize];
            (gl.ty, gl.space, gl.init)
        };
        let class = Self::class_of(space)?;
        let t = self.ty(ty)?;
        let p = self.b.pointer(class, t);
        let init = match init {
            Some(c) => Some(self.constant(c)?),
            None => None,
        };
        let id = self.b.variable(p, class, init);
        self.res.globals.insert(g, id);
        Ok(id)
    }

    /// A load through a `PhysicalStorageBuffer` pointer, aligned to `align`.
    pub fn load_aligned(&mut self, ty: Id, p: Id, align: u32) -> Id {
        self.emit(SpvOp::Load, ty, &[p, MemoryAccess::ALIGNED.bits(), align])
    }

    fn finish(mut self) -> R<Vec<u32>> {
        let model = self.io.model;
        self.b.entry_point(model, self.function_id);
        self.io.modes(&mut self.b, self.s, self.function_id)?;
        let notes = self.notes();
        for text in notes.strings() {
            self.b.processed(text);
        }
        Ok(self.b.finish())
    }

    fn notes(&self) -> larp_bind::Notes {
        larp_bind::Notes {
            block: self
                .res
                .block
                .as_ref()
                .filter(|b| b.size > 0)
                .map(|b| (b.size, b.indirect)),
            wave: self.s.wave_size,
            static_samplers: self.s.samplers,
            inputs: self.io.vertex_inputs(self.s),
        }
    }
}
