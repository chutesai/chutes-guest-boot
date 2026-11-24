# TDX guest firmware rebuild: OVMF.inteltdx.fd

`firmware/OVMF.inteltdx.fd` (sha256 `01731a86fa3665caccaa4a1906cdd9276b0a53fc5921dbcc70970219ac942169`, 4194304
bytes) is the TDVF that the bare-metal TDX host gives QEMU for every TDX guest, so it determines the
guests' MRTD and RTMR0. It is a plain upstream build, not a distribution binary. The source is
tianocore edk2 tag `edk2-stable202605` (commit `b03a21a63e3bd001f52c527e5a57feddb53a690b`, with the
submodule commits pinned in the script). The build is
`build -p OvmfPkg/IntelTdx/IntelTdxX64.dsc -a X64 -t GCC -b RELEASE` with no extra `-D` or `--pcd`
options, after `make -C BaseTools` and `source edksetup.sh`. The toolchain is Ubuntu 24.04's:
gcc-13 13.3.0-6ubuntu2~24.04.1, binutils 2.42-4ubuntu2.10, nasm 2.16.01-1build1, acpica-tools
20230628-1, make 4.3-4.1build2 and python3 3.12, taken from
`snapshot.ubuntu.com/ubuntu/20260620T000000Z` on the
`ubuntu-base-24.04.4-base-amd64.tar.gz` base (sha256
`c1e67ef7b17a6300e136118bd1dc04725009cb376c1aad10abcf8cd453628d58`).

## Files

- `rebuild-ovmf-inteltdx.sh` rebuilds the file from that source and compares it byte for byte. Run it
  rootless with bubblewrap: it builds a sysroot from the pinned `ubuntu-base-24.04.4` tarball. It can
  also run as `inside` in an Ubuntu 24.04 container or VM. It prints `REPRODUCED` and exits 0 only on
  an exact match. It downloads about 1 GB (edk2 with submodules and the packages).
- `tested-environment-dpkg-versions.txt` is the package list (`dpkg-query`) of the Ubuntu 24.04
  environment of a matching build from the `20260620T000000Z` snapshot.

## Provenance record

`firmware/OVMF.inteltdx.fd.provenance.json` (`chutes.firmware-input.v1`) declares the tag and the
commit. The record has no field for the snapshot, the package versions, the base tarball or the build
command; the script pins them and this file lists them.

- `build_container_digest` and `toolchain_lock` are `not-declared`: this rebuild uses a sysroot
  built from the base tarball, not a digest-pinned container, and has no build lock.
- `reproduced` is `false`: `true` means two build records signed by two distinct builder keys whose
  output is the declared digest, as in the `OVMF.amdsev*.fd` records. This firmware has one unsigned
  rebuild.

## Rebuild results

The build is byte-identical with the toolchain from the 2026-06-20 and the 2026-11-01 snapshots
(same gcc, binutils, nasm and iasl versions; libc and Python patch levels differed), and whether
the tree is built in `/tmp/edk2-tdvf-build` or elsewhere. The binary embeds no build paths,
debug directories or timestamps. Its vendor string is upstream's `EDK II` with no version string. The
variable store is empty, with no Secure Boot keys. The image includes the UEFI Shell and TdTcg2Dxe.
The TDVF metadata lists BFV at 0xFFC84000 (0x37C000 bytes, measured into MRTD) and CFV at 0xFFC00000
(0x84000 bytes).

The toolchain version is part of the pin: building the same source with GCC 15.2 gives different
bytes in 90 of 93 firmware files (Ubuntu 25.10 gives `4f9e9a46...`, Ubuntu 26.04 gives
`80b96994...`).

No Ubuntu or Debian package ships these bytes, including the Canonical TDX PPA. The checked packages
are:

- Ubuntu `ovmf-inteltdx`: all 17 versions from 2025.02-8ubuntu2 to 2026.05-2ubuntu3.
- Ubuntu `ovmf`: 11 versions from 2024.02-2 to 2026.05-2ubuntu3.
- Ubuntu `ovmf-generic`: 2025.11-3ubuntu7 and 2026.05-2ubuntu3.
- Debian `ovmf` and `ovmf-inteltdx`: 2025.11-5, 2026.02-3, 2026.05-1, 2026.05-2, 2026.05-3 and 2026.08+ds-1.
- The kobuk-team/tdx-release PPA `ovmf` packages: 2024.02-3+tdx1.0 and 2024.05-2ubuntu0.1+tdx1.0.

Since 2025.11, the distribution `ovmf-inteltdx` packages ship only the Microsoft-keyed
`OVMF.inteltdx.ms.fd`.

## Trust

A verifier who runs this rebuild still trusts:

- Ubuntu's compiled toolchain packages, authenticated by the Ubuntu archive signing key through the
  snapshot's InRelease;
- GitHub serving the edk2 tag, which is checked against the pinned commit and submodule commits;
- the upstream edk2 source itself.

No second, independent toolchain is used to cross-check the compiler (no diverse double-compiling).
