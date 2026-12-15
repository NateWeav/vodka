# Testing tiers

VODKA is tested at three levels. Each is cheaper and faster than the next one, and each checks less.

| Tier | Where | Runs | Decides |
| --- | --- | --- | --- |
| 1. CI | GitHub Actions, CPU only | Every pull request | Merge gate |
| 2. Windows + NVIDIA | A rented Windows GPU machine | Before a release, or for a performance change | Performance, VRAM and the final say |
| 3. Smokebox | One rented Linux box with 4 GPUs, under Proton | On demand | Launches, crashes, hangs, lost devices. Advisory only |

## Tier 1: CI

`.github/workflows/check.yml` (Windows checks, `windows-2025`, no GPU) runs on every pull request:

- `scripts/tests/build-release.ps1`: packaging with temporary release files.
- `scripts/check.ps1`: library tests of the runtime crates, the `larp` CLI tests, the v0.7.2 shader cache compatibility checks, and the launcher (web UI tests and build, Tauri tests).
- A fresh compile of every `shaders/replace/*.hlsl` file with the Windows SDK's DXC. The `larp` build script compiles them with validation on. The workflow then checks that each `.dxil` output exists and carries the validator's digest.
- Library tests of `larp-pe`, `larp-bind`, `larp-tracy` and `larp-vk`, and a build of `larp-vk`'s integration tests. Those tests need a Vulkan device, so CI compiles them but does not run them.

Cargo output is cached with `Swatinem/rust-cache`. Tests that need a hardware D3D12 or Vulkan device skip themselves or are marked `#[ignore]`. Tests skipped by name are listed with a reason in the workflow. The byte-for-byte comparison with v0.7.2's compiled shaders (`shipped_replacements`) is skipped in CI because it only holds with the release DXC. Run it locally after building with that compiler. Run the same checks locally with `.\scripts\check.ps1`.

`.github/workflows/linux.yml` checks the Linux wrapper scripts and the native launcher. `.github/workflows/smokebox.yml` lints and tests the Tier 3 tools (`tools/smokebox/`) against a fake `vastai` CLI, without renting a box.

## Tier 2: real Windows with NVIDIA (manual)

Use this tier for frame rate, frame times, VRAM and anything that depends on the D3D12 driver, DLSS, Streamline or Reflex. Only real Windows on an NVIDIA RTX card has the final say on those results.

- Rent a Windows GPU machine by the hour. Options include TensorDock (consumer RTX cards) and AWS `g6` (NVIDIA L4, with NVIDIA's Windows driver). Stop or delete it when you finish.
- Record sessions and compare them as described in [performance benchmarks](performance-benchmarks.md) (`scripts/bench-regression.ps1`) and [visual regression](visual-regression.md).
- Copy the same build and game version to the baseline and candidate runs. Keep the GPU, driver and settings the same between them.

No automation is provided for this tier yet.

## Tier 3: the smokebox (Vast.ai, Linux, Proton)

A single rented Linux instance with four GPUs runs one VODKA build in four parallel lanes, under Proton and headless gamescope. Each lane checks whether the game launches and keeps running without crashing, hanging or losing its device. Repeating the run on the same build helps catch intermittent crashes cheaply. Setup, variables and commands are in [`tools/smokebox/README.md`](../tools/smokebox/README.md).

Keep these limits in mind:

- **It is not a merge gate.** Proton, vkd3d-proton and the Linux driver are a different stack from Windows D3D12. A pass on Linux does not prove the Windows build works, and a failure can come from the Linux stack. Frame rate and VRAM numbers do not transfer to Windows. Use Tier 2 for those.
- **The host is untrusted.** Someone else's machine runs the box. Copy only what a run needs: the build, the game image and the scripts. Never put your Vast API key, GitHub tokens or personal files on it. The box gets Vast's per-instance key, and an ephemeral, tagged Tailscale key. Treat its results as advice.
- **Stopped is not free.** A stopped instance still bills for its disk. Vast can also bill bandwidth, including the game image download on a fresh box. The watchdog and the nightly hard stop stop the box, but they never destroy it. Destroy instances you no longer need.
- **Restarts can stall in SCHEDULING.** A stopped instance can only start again on its own machine. If that machine's GPUs are rented to someone else, the start waits. `box.py up` gives up after two minutes, rents a fresh box and keeps the old one stopped. A fresh box downloads the game image again, and its disk bills separately until you destroy the old instance.
