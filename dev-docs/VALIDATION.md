# Runner validation

16 November 2026. These results validate the runner with a small independent
CMake/C++23 smoke project, not a completed key-encoding implementation.

- Eight Python regression tests pass: working-source capture/exclusions,
  deterministic snapshots, incremental synchronization/deletions, corrupted
  payload rejection, safe transport arguments, explicit compiler/login
  resolution, parallel/sequential scheduling and aggregate failure handling.
- A pure Python wheel builds and installs. The CLI is installed in private
  `.gci/venv` environments on the two Windows hosts, the Pi and the Mac.
- Seven platforms received the same snapshot concurrently and completed Debug
  and Release configure/build/CTest/install runs. Compiler executable, exact
  version, host architecture and target architecture expectations were enforced.

| Platform | Actual compiler | Execution |
| --- | --- | --- |
| Pi, ARM64 Linux | GCC 14.2.0 | Native |
| WSL, x86-64 Linux | GCC 14.3.0 | Native WSL |
| WSL, x86-64 Linux | Clang 18.1.8 | Native WSL |
| Dabeest, x86-64 Windows | MSVC 19.44.35228.0 | Native |
| Magenta, x86-64 Windows | MSVC 19.33.31630.0 | Native |
| Mac, ARM64 | AppleClang 21.0.0.21000099 | Native |
| Mac, x86-64 target | AppleClang 21.0.0.21000099 | Apple Silicon plus Rosetta |

The CMake smoke project was also launched through the installed CLI on each of
the four machines against its native platform. Sequential execution of the Pi
and Dabeest platforms passed. A simultaneous attempt to use the same Pi cache
from two controllers was refused by the lock, then passed after the other run
completed. No remote reference repository or scratch directory was modified.

All four controllers can now reach all seven configured platforms: 28 of 28
environment probes pass. Each controller also completed the full seven-platform
smoke matrix, with Debug and Release configure/build/CTest/install runs on every
platform: 28 platform runs and 56 build configurations passed. Every controller
captured the same smoke-project source snapshot. Targets within each matrix ran
in parallel; controller matrices ran successively to avoid shared-cache locks.

The Mac's existing RSA identity has a nonstandard filename, so its private GCI
config now selects it explicitly. The Pi's existing RSA identity was already
authorized. Private configs on all four machines now select the appropriate
existing identities and a private `~/.gci/known_hosts` file. Host keys were
obtained through authenticated connections (or an already trusted and verified
entry). Strict host-key checking is enabled; agent and X11 forwarding are disabled
for GCI connections. Original private configs were backed up before changes.
No private keys were copied, no authorized-key lists were changed, and no
machine/login configuration was added to the repository.

The successful full-matrix reports are under each controller's private
`~/.gci/runs/` directory:

| Controller | Report directory |
| --- | --- |
| Dabeest | `20261116-155349-w0y4i6p6` |
| Mac | `20261116-155354-x6qpucw2` |
| Pi | `20261116-155359-9pnfcr37` |
| Magenta | `20261116-155403-8tx6iwbo` |

The two Windows compilers have different installed toolset versions. Exact
versions are explicit in private configs, but this does not establish full
alignment with any particular GitHub runner image. Native Intel Mac hardware,
sanitizer runs and the future encoder test suite are not covered by these smoke
results. Project-owned CTest consumer checks remain required for real libraries.

Full logs, source archives and JSON summaries are retained under each
controller's private `~/.gci/runs/` directory. Machine login details and configs
are outside the workspace. The committed example contains placeholders only.
