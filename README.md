# gyldan-gci

Run a CMake project's current working source on local, SSH and WSL platforms.
All platforms receive the same content-addressed snapshot. Builds run in
parallel by default; each platform retains its own incremental build cache.
No commit, Git push or GitHub round trip is required.

## Install

Requires Python 3.9+ and Git on the controller, Python 3.9+, CMake 3.25+, CTest,
a C++23 toolchain and the project's chosen build tool on each execution host.
SSH targets need key/agent authentication and a POSIX-compatible login shell;
Git Bash is supported for Windows SSH servers. WSL transport is available to
Windows controllers. Only the controller requires PyYAML; workers use the
standard library and are streamed automatically.

```console
python -m venv ~/.gci/venv
# Activate that environment using the command appropriate to your shell.
python -m pip install -e /path/to/gyldan-wz/gyldan-gci
```

For a regular installation, omit `-e`, or build and install a wheel with
`python -m pip wheel .` and `python -m pip install path/to/gyldan_gci-*.whl`.
The installed command is `gyldan-gci`; `python -m gyldan_gci` is equivalent.
Install the CLI on each machine from which you want to launch runs. A machine
acting only as a worker does not need this package installed.

## Private configuration

Copy `examples/config.yml` to **`~/.gci/config.yml` on each controller** and
edit it for that machine. This file is outside the workspace. Keep login
details, SSH options, host cache paths and machine-specific tool paths there.
Use SSH keys/agents or aliases in `~/.ssh/config`, never stored passwords.
The CLI does not disable SSH host-key verification.

Platforms are named entries under `platforms:`. For example, `rpi`, `win11-x64-ntfs`,
`macos-arm`, `macos-x86`, `wsl-gcc` and `wsl-clang` can select different hosts,
architectures or compiler profiles. The names are labels chosen in your private
config; configure `-A x64` for a 64-bit MSVC build. Here `win11-x64-ntfs` conventionally
means x86-64; use a separate explicitly configured platform for 32-bit Windows.

Each platform has a `host`, a separate `login` mapping (`user`, optional `port`,
`identity_file` and `proxy_jump`), and an `environment` mapping. The latter
requires `system`, `host_arch`, `target_arch`, `generator`, and a `compiler`
with `id`, `cxx` (executable path) and `major`. Set `compiler.version` to pin
the complete version reported by CMake, including patch/build fields. Real
machine configs should record this full version. For MSVC also select the
generator architecture and installed toolset version; for macOS explicitly
select `osx_architectures` when targeting a particular architecture.

The runner passes the compiler path to CMake and verifies the actual executable,
family, major/full version and target architecture after configuration, before
building. The target check reads CMake's compiled C++ ABI probe to identify
the CPU architecture and pointer width. A missing or unrecognized probe fails
the target check. For a universal macOS target, use a semicolon-separated
`target_arch` such as `arm64;x86_64`. Every requested slice must match.
The worker records widths for each compiled architecture in the report.

Each platform selects `transport: ssh`, `local` or `wsl`. `local_names` may list
native hostnames that should run locally instead of SSH back to themselves.
An SSH Windows host must use Git Bash (not cmd.exe); its `python` field normally
names `python`, while Linux/macOS normally use `python3`. `path_prepend` supplies
tool directories such as Homebrew's bin without relying on interactive shell
initialization. Compiler families/major versions and native host architecture
can be enforced with `expect`; actual compiler versions are always recorded.

To reach WSL through a Windows SSH host from Linux/macOS, use `transport: ssh`
with `executor: wsl`, a Windows SSH `host`/`login`, and optional `distribution`.
On that Windows host, matching `local_names` automatically uses direct WSL
transport. The source payload goes through stdin in both cases.

`profiles` are optional shared configuration mappings. Defaults are overlaid by
a profile, then by the platform entry. Nested mappings are replaced rather than
recursively merged. This keeps each platform's environment/expectations explicit.

For an x86-64 build on an Apple Silicon Mac, explicitly select
`-DCMAKE_OSX_ARCHITECTURES=x86_64` and ensure Rosetta is installed to execute
tests. This is emulated x86-64 validation, not a native Intel Mac. Hosted Intel
Mac CI remains the native check. Distinct platforms receive distinct caches.

## Run

From the C++ repository being tested:

```console
gyldan-gci --platforms rpi,win11-x64-ntfs,macos-arm,macos-x86 --parallel
gyldan-gci --platforms rpi,win11-x64-ntfs,macos-arm,macos-x86 --sequential
```

Other useful invocations:

```console
gyldan-gci --repo ../gyldan-key-encoding --parallel
gyldan-gci --repo gyldan-query --repo gyldan-base --repo gyldan-key-encoding   # a collection
gyldan-gci probe --platforms rpi,win11-x64-ntfs,macos-arm
gyldan-gci list
gyldan-gci --dry-run
gyldan-gci --platforms wsl-gcc,wsl-clang,rpi --max-workers 2
gyldan-gci --platforms rpi --test-environments btrfs
gyldan-gci --config /path/to/private/config.yml --repo /path/to/cpp-repo
```

On Linux, a platform can define named `test_environments` in the private
configuration. Each entry specifies an existing absolute `fixture_root` and
an expected `filesystem` as reported by `findmnt`. GCI builds once per preset,
then runs CTest once per selected environment using those artifacts. Each
test run gets a fresh temporary directory on the checked filesystem and its
own result and JUnit file. Omit `--test-environments` to select all configured
environments. A filesystem mismatch fails that environment and leaves the
others eligible to run. A platform with no test environments runs CTest once.

The Pi example keeps its cache and build scratch on external XFS and tests on
XFS and Btrfs. The optional Linux `build_mount` requires the configured cache
to be on a mount distinct from the system root. GCI checks the effective mount
of the cache, source, build, install and scratch directories, including the
tool and pip caches. It refuses paths on a different nested mount and
serializes configure and build across requests using the same cache root.

`--parallel` and `--sequential` are mutually exclusive argparse flags. Parallel
execution is the default. `--max-workers` caps concurrent platforms; per-host
`build_jobs` caps each compiler/test invocation. Avoid oversubscribing small
machines when several platforms share one host. With no platform selection,
all entries except `enabled: false` run. Explicit selection of an unavailable
platform fails rather than reporting a skip as a pass.

A test run requires at least one preset per selected platform. Omit
`presets` to use `debug` and `release`. An empty list is allowed for
`list` and `probe` and is rejected by test runs, including test dry runs.

`probe` checks Python, CMake, CTest and an optional `compiler_probe` command. It
does not compile a project and is not evidence of a successful project build.

## Source transfer and build sequence

1. Read Git's tracked and untracked non-ignored file list for the selected repo.
   Capture working-tree bytes, including uncommitted changes and deletions.
2. Always exclude scratch, build, Git metadata, virtual environments and common
   generated directories. Do not transmit submodule trees or symlinks silently;
   unsupported entries fail with a diagnostic. Git executable bits are retained.
3. Compress one source snapshot and a SHA-256 manifest. Stream the same payload
   to every worker over SSH, directly to local Python, or through WSL. Worker
   code goes through stdin so Windows SSH command-line limits do not truncate it.
4. Verify the manifest, all file hashes and that source paths are distinct on
   the worker filesystem before updating a private owned cache. When reusing a
   cache, probe new names in temporary directories that inherit the affected
   source directory's lookup policy. WSL 1 does not inherit per-directory
   NTFS case settings, so a probe there can reject names the live directory
   would otherwise distinguish. Replace changed source files, preserve
   unchanged timestamps, and remove only files recorded in the previous
   source manifest. Remote reference repos and scratch directories are never
   used as build destinations.
5. For each configured preset (normally Debug and Release), configure, verify
   compiler expectations, build, and run CTest with `--no-tests=error`. Once all
   selected test environments for the preset pass, install the package into a
   snapshot-specific prefix. Presets must enable the project tests.
   Package-consumer and source-consumer checks should be CTest tests in the
   project so local runs and GitHub Actions execute the same checks.
6. Print platform completion as it arrives and write a combined JSON summary
   plus separate full logs under `~/.gci/runs/` on the controller. JUnit files
   remain in each worker's build directory.

No production dependency changes or toolchain installation happen during a run.
Provision compilers separately, then pin their selection in private config and
the corresponding CI jobs. A mismatched configured expectation fails before
building. Missing tools, SSH failures, compilation/test failures and timeouts
are failures; one failed platform does not stop the others. Exit status is 0
only when all selected platforms pass, 1 for execution failures, and 2 for CLI
or configuration errors.

The snapshot is captured once before dispatch. Do not edit source during capture:
per-file changes during a read are detected, but this is not a filesystem-wide
atomic snapshot. The selected repo must be independently configurable; external
workspace member dependencies are not implicitly copied. Prefer installed
packages; use repeatable `--dependency NAME=PATH` arguments when testing current
working changes in dependent members:

```console
gyldan-gci --repo gyldan-store --dependency gyldan-base=gyldan-base --dependency gyldan-testing=gyldan-testing --platforms rpi,win11-x64-ntfs,win10-x64-ntfs,macos-arm,macos-x86,wsl-gcc,wsl-clang --parallel
```

Each explicitly named dependency uses the same Git-listed working-source
snapshot rules and exclusions, including exclusion of scratch directories.
The combined manifest is verified on every worker. Dependencies live only in
the owned source cache's `_gci_deps/NAME` directory; CMake receives that directory
as `GYLDAN_DEPENDENCY_ROOT`. A project must explicitly resolve its CMake packages
from that root. This does not recursively infer or download dependencies.

### A collection of repositories

A project that finds its workspace members as sibling directories, as they sit
in a GWZ workspace, is sent with them as a collection: give `--repo` once for
each repository.

```console
gyldan-gci --repo gyldan-query --repo gyldan-base --repo gyldan-key-encoding --parallel
```

Each repository is snapshotted by the same rules and goes into the source tree
under its own directory name, so they arrive side by side: `gyldan-query/`,
`gyldan-base/`, `gyldan-key-encoding/`. The project built is the first `--repo`,
or the one named with `--project NAME`; only it needs a `CMakeLists.txt`, and
CMake configures in its directory, where `../gyldan-base` resolves. The order of
the other repositories does not matter. Two repositories with the same directory
name, or one inside another, are refused. `--dependency` still works with a
collection and places its trees under the project's `_gci_deps/NAME`.

A collection has its own cache on each worker, named after the project and the
set of repositories (`gyldan-query.with-598bb5e0`), so it never churns the
project's single-repository cache or another collection's. One `--repo`, or
none, behaves exactly as before: the same snapshot, hash and cache. The summary
of a collection run records the project and every member.

Cache locks prevent simultaneous runs from changing the same platform's source
and build tree. An interrupted process may leave a lock; check the recorded PID
and host before removing it manually. Do not clear a lock belonging to a live
run. After lock recovery, the next run removes any recorded source path probe
before refreshing or building the source. Compiler/configuration changes select
a separate cache. Build caches and per-run source archives are retained for
diagnosis; prune them when idle.

SSH must be reachable from the controller, not just from one central machine.
Private configs can differ between machines to account for SSH aliases, keys,
available tools and WSL distributions. No SSH credentials are copied by the CLI.

## Development

```console
python -m unittest discover -s tests -v
```

The regression suite covers source exclusions and working edits, deterministic
snapshots, incremental synchronization, deletion propagation, integrity rejection
and transport validation. Cross-platform CMake smoke builds additionally verify
the SSH/local/WSL path; they do not establish encoder implementation correctness.
