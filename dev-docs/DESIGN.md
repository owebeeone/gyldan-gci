# gyldan-gci design

`src/gyldan_gci/cli.py` owns argparse, private YAML configuration, a deterministic
source snapshot, transport selection, concurrent dispatch and local reports.
`worker.py` is a standard-library-only payload streamed before the source tar.
It validates source hashes, synchronizes an owned host cache under a lock, then
runs the configured CMake presets and CTest/install sequence.

One thread per selected platform waits on independent subprocesses. Sequential
mode uses one worker thread; bounded parallel mode caps thread count. Each host
build has its own compiler/test job limit. Neither failure nor slow completion
of one target blocks dispatch to another. A short Python bootstrap avoids long
Windows SSH command lines. Local, SSH and WSL transports run the same worker.

Git is read only for source enumeration and executable metadata. The snapshot
contains working file bytes rather than Git history; no Git remote is needed.
The worker refuses symlinks/path traversal and verifies every hash before source
synchronization. Its marker and lock restrict changes to a private managed cache.
Only files listed in a previous manifest can be deleted. Build configuration
changes get distinct cache namespaces; unchanged file timestamps are retained.

Private config and SSH identities remain on the launching machine. Example
configuration has placeholder addresses only. Remote workers need Python/CMake
and toolchains but not PyYAML or an installed controller package. CMake supplies
the selected compiler metadata and a compiled C++ ABI probe. The worker verifies
architecture and pointer width from the probe, including all slices in a
universal binary. With a multi-config generator it selects the build
configuration for CMake's probe and isolates the cache by that selection.
These checks describe the configured compiler and its flags. CMake targets
that override their own architecture have their own validation obligations.
The README describes environment provisioning and retained-cache cleanup
limits, source snapshot consistency and project-owned consumer tests.
