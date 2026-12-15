//! SPIR-V emission: the lowering's module (`super::Module`) written as a
//! SPIR-V 1.6 module for a Vulkan 1.3 host, instead of as DXIL bitcode.
//!
//! The lowering does not know which it is writing for. Its module is LLVM-
//! shaped SSA whose only DXIL parts are the `dx.op` calls, the handles and
//! the metadata `Shader::finish` adds; this writer takes the module after
//! the clean-up passes (`super::opt`) and the lane pairs rewrite, reads each
//! `dx.op` by its opcode (the intrinsics' vocabulary, [`intrinsics`]), and
//! gives the handles the Vulkan host's bindings ([`resources`]), which
//! follow `larp_bind`:
//!
//! * a view the code picks from the heap is element `index` of the array
//!   at [`larp_bind::HEAP_BINDING`] of the set of its [`larp_bind::HeapKind`]
//!   (the kind by what the code does with it: the handle's properties);
//!   samplers likewise from [`larp_bind::SAMPLER_SET`];
//! * immediate samplers are binding `n` of the stage's own set;
//! * the root arguments are the stage's block of push constants laid out
//!   by [`larp_bind::block`] ([`root_args`] gives them, in the root
//!   signature's order): the user data as root constants, a root view as its
//!   buffer's device address read through a `PhysicalStorageBuffer` pointer,
//!   or as a heap index where the host binds it as a table of one view
//!   ([`root_view_is_table`]);
//! * stage inputs and outputs at the location of their signature register,
//!   component their first column ([`interface`]).
//!
//! Control flow is made structured by [`structure`]; nothing is flattened.
//! What the host must know of a module and cannot read from its code goes
//! in as [`larp_bind::Notes`].
//!
//! A construct this writer has no exact form for is refused with a
//! [`ShaderError`], never guessed.

mod builder;
mod function;
mod interface;
#[cfg(test)]
mod intrinsic_tests;
mod intrinsics;
#[cfg(test)]
mod programs;
mod resources;
mod structure;
#[cfg(test)]
mod tests;
#[cfg(test)]
pub(crate) mod vulkan;

use std::cell::RefCell;

use crate::ShaderError;

pub(crate) use function::write;

/// What a SPIR-V translation is asked for beyond the program.
#[derive(Clone, Debug, PartialEq, Eq, Default)]
pub struct SpirvOptions {
    /// The device's largest subgroup size (`maxSubgroupSize` of its
    /// subgroup size control). 32 has a console wave64 compute program
    /// lowered for waves of 32, as `set_host_max_wave(32)` does for D3D12;
    /// 64 (or 0: not said) keeps it in waves of 64 where it needs them. A
    /// module that needs a size says so in its notes.
    pub max_subgroup: u32,
    /// The device's smallest subgroup size (`minSubgroupSize`; 0: not
    /// said). A device of 64-lane subgroups that also runs 32 (AMD RDNA)
    /// has a program that does not translate for 64 lanes tried once more
    /// with the forms for 32, as `translate` does on such a D3D12 host;
    /// the module then asks for subgroups of 32 in its notes.
    pub min_subgroup: u32,
    /// A pixel stage of a mesh pipeline: the signature rows of its inputs
    /// the mesh stage writes per primitive. Vulkan links those only when
    /// both sides say so (`PerPrimitiveEXT`), which the pixel program alone
    /// cannot know.
    pub per_primitive_rows: Vec<u32>,
}

thread_local! {
    /// The SPIR-V translation running on this thread ([`with_spirv`]).
    static SPIRV: RefCell<Option<SpirvOptions>> = const { RefCell::new(None) };
}

/// Runs `f` with every shader the emitter finishes on this thread written
/// as SPIR-V with `options`.
///
/// Promoted bindings (`LARP_PROMOTE_BINDINGS`) are turned off for the
/// translation: they are extra D3D12 root parameters and descriptor ranges
/// (`emit::PROMOTED_*`) that `larp_bind`'s push-constant block and this
/// writer's bindings do not lay out, so a SPIR-V stage keeps the stock
/// interface (`HostShader::root_args`).
pub(crate) fn with_spirv<R>(options: SpirvOptions, f: impl FnOnce() -> R) -> R {
    crate::emit::with_promote_cbvs_disabled(|| with_spirv_options(options, f))
}

fn with_spirv_options<R>(options: SpirvOptions, f: impl FnOnce() -> R) -> R {
    let was = SPIRV.with(|s| s.replace(Some(options)));
    struct Restore(Option<SpirvOptions>);
    impl Drop for Restore {
        fn drop(&mut self) {
            let was = self.0.take();
            SPIRV.with(|s| *s.borrow_mut() = was);
        }
    }
    let _restore = Restore(was);
    f()
}

/// The SPIR-V translation running on this thread, if any.
pub(crate) fn options() -> Option<SpirvOptions> {
    SPIRV.with(|s| s.borrow().clone())
}

/// Whether the lowering on this thread takes the forms of a host of 32-lane
/// waves because a SPIR-V translation says so (`None`: no SPIR-V
/// translation, the process-wide setting holds).
pub(crate) fn host_wave32() -> Option<bool> {
    SPIRV.with(|s| s.borrow().as_ref().map(|o| o.max_subgroup == 32))
}

/// Whether the device of the SPIR-V translation on this thread runs
/// subgroups of 64 lanes as its widest and of 32 too (`None`: no SPIR-V
/// translation, the process-wide setting holds).
pub(crate) fn host_runs_wave64() -> Option<bool> {
    SPIRV.with(|s| {
        s.borrow()
            .as_ref()
            .map(|o| o.max_subgroup == 64 && o.min_subgroup != 0 && o.min_subgroup <= 32)
    })
}

/// The kinds of root view a stage reads.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum RootView {
    Cbv,
    Srv,
    Uav,
}

/// Whether the host binds root view `slot` of kind `kind` as a table of
/// one view rather than as a root descriptor (a buffer by address).
/// `positions` says whether a root UAV slot is one of the ray-tracing
/// positions' (`larp-gpu`'s `rt::is_positions_slot`, which replacement
/// shaders bind; no translated shader reads them).
///
/// A one-view table: the title's root UAVs, a view of the buffer's host
/// copy whose size bounds the shader's writes, and the lists of the tables
/// ([`crate::emit::SLOT_TABLES`]), which the view of the scratch chunk bounds.
/// Everything else is a root descriptor: the title's root SRVs and
/// constant views, at their bytes in the host copy, and the host's own
/// (the tables of strides and of raw view shifts, the directory of title
/// memory by address and its fault notes, ray tracing's).
pub fn root_view_is_table(kind: RootView, slot: u8, positions: impl Fn(u8) -> bool) -> bool {
    match kind {
        RootView::Uav => {
            !(slot == crate::emit::SLOT_FAULTS
                || slot == crate::emit::sites::SLOT_RT_COUNTS
                || positions(slot))
        }
        RootView::Srv => slot == crate::emit::SLOT_TABLES,
        RootView::Cbv => false,
    }
}

/// The root arguments a stage sees on a Vulkan host, in the root
/// signature's order: its user data as root constants (`user_data_dwords`,
/// if any), then its root CBVs, root SRVs and root UAVs, each a root
/// descriptor or a table of one view ([`root_view_is_table`]).
pub fn root_args(
    user_data_dwords: u32,
    cbvs: &[u8],
    srvs: &[u8],
    uavs: &[u8],
    positions: impl Fn(u8) -> bool,
) -> Vec<larp_bind::Arg> {
    let mut args = Vec::new();
    if user_data_dwords > 0 {
        args.push(larp_bind::Arg::Constants(user_data_dwords));
    }
    for (slots, kind) in [
        (cbvs, RootView::Cbv),
        (srvs, RootView::Srv),
        (uavs, RootView::Uav),
    ] {
        for &slot in slots {
            args.push(if root_view_is_table(kind, slot, &positions) {
                larp_bind::Arg::Table
            } else {
                larp_bind::Arg::Address
            });
        }
    }
    args
}

/// The binding stage of shader `s`.
pub(crate) fn stage_of(s: &crate::emit::shader::Shader) -> larp_bind::Stage {
    if s.geometry.is_some() {
        larp_bind::Stage::Geometry
    } else if s.mesh.is_some() {
        larp_bind::Stage::Mesh
    } else if s.threads.is_some() {
        larp_bind::Stage::Compute
    } else if s.pixel {
        larp_bind::Stage::Pixel
    } else {
        larp_bind::Stage::Vertex
    }
}

/// The refusal of a construct the writer has no exact form for.
pub(crate) fn refuse(what: &'static str) -> ShaderError {
    ShaderError::Unsupported { offset: 0, what }
}
