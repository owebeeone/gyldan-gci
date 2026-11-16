# gyldan-gci requirements

- An installable Python 3.9+ CLI named `gyldan-gci`, parsed with argparse.
- Select comma-separated `--platforms` and mutually exclusive `--parallel` or
  `--sequential`; parallel by default. Limit compiler jobs per platform.
- Launch from Windows, Linux and macOS, including the four development machines.
- Read machine/login configuration from `~/.gci/config.yml`, never committed
  login details. Honour SSH aliases/keys and normal host-key verification.
- A platform label resolves to an explicit host, separate login, OS/host and
  target architecture, generator/toolset and compiler executable/family/version.
  Verify actual CMake selection rather than relying on shell defaults.
- Test current source without Git commits/pushes, including untracked source.
  Exclude scratch/build trees; preserve reference workspaces on execution hosts.
- Send one verified source snapshot to every platform. Retain incremental host
  caches, isolate platform configurations and prevent concurrent cache mutation.
- Use CMake presets, build, CTest and install consistently with CI. Record actual
  toolchains and fail configured compiler/architecture expectations that differ.
- Report each platform independently and aggregate failures without serializing
  independent platforms. Save local logs and a machine-readable summary.
- Expose an environment probe separately from a successful C++ test run.
- Source/installed-package consumer tests remain project-owned CTest checks.

This is development tooling, not a Gyldan database production dependency.
