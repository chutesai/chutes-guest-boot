# chutes-guest-boot

The measured boot chain of Chutes' confidential guests: the guest firmware (OVMF for Intel TDX and
AMD SEV-SNP) and the guest kernel, with the patches, locks, toolchain images and scripts that
rebuild them byte for byte.

The firmware is part of every launch measurement. On a bare-metal TDX host, QEMU boots the guest
with `OVMF.inteltdx.fd`, which sets MRTD and RTMR0. On a bare-metal SEV-SNP host, the launch
digest covers `OVMF.amdsev.fd` (CPU guests) or `OVMF.amdsev.1g.fd` (GPU guests). The kernel image
is measured too (RTMR1 on TDX, the kernel hashes table on SEV-SNP). Rebuilding these files and
checking that they equal the committed firmware and the kernel digests below is the first step of
recomputing a guest's launch measurement.

## What it rebuilds

| File | sha256 | Built from |
|---|---|---|
| `firmware/OVMF.inteltdx.fd` | `01731a86fa3665caccaa4a1906cdd9276b0a53fc5921dbcc70970219ac942169` | edk2 `edk2-stable202605`, `OvmfPkg/IntelTdx/IntelTdxX64.dsc`, unpatched (`firmware/tdvf-rebuild/`) |
| `firmware/OVMF.amdsev.fd` | `5ad8f261368a1f85110e2ce67d56b2a03962963c7c10d23dcabc8cd05a7aca55` | edk2 `edk2-stable202605`, `OvmfPkg/AmdSev/AmdSevX64.dsc`, patches FW-1 to FW-4, variant `cpu` |
| `firmware/OVMF.amdsev.1g.fd` | `9788c5933fdc7d9881ab13f66d7ee8aa1a1f0773ea1003553fd62971e6cfbc60` | the same, variant `gpu` (1 GiB page tables) |
| `vmlinuz-7.0.0-30-generic` | `94d4efd4fca2f9812d6fa18fb6bb8928da0534f6e59f547ce363680377543969` | Ubuntu `linux` `7.0.0-30.30` with the nine kernel patches (the Ubuntu 26.04 guest line) |
| `vmlinuz-7.0.0-28-generic` | `c6b8ad3122724d8e8f90bed69ea6e29fce5d1c5f73c8845c6d61eadb50465ac6` | Ubuntu `linux-hwe-7.0` `7.0.0-28.28~24.04.1` with the same patches (the Ubuntu 24.04 HWE line) |

The firmware files are committed with their `.sha256` and `.provenance.json` records. The kernel
images are not committed: a bare-metal guest image keeps Ubuntu's kernel packages and replaces
only the bzImage with this rebuild, after checking its sha256 against the lock's
`expected_sha256`.

Chutes' bare-metal SEV-SNP hosts launch guests with the two SEV-SNP files here, both built with
the patches FW-1 to FW-4: `OVMF.amdsev.fd` for CPU guests and `OVMF.amdsev.1g.fd` for GPU guests.
The `OVMF.amdsev.fd` in [chutesai/sek8s](https://github.com/chutesai/sek8s) is a different build,
with its own patches, for the images that repository builds.

## The patches

Each firmware patch names its change on its `Subject:` line (FW-1 to FW-4). Each kernel patch
names it on the line after its SPDX line (K-A to K-E and K-G to K-J). There is no K-F patch: that
change is the kernel command-line token `efi=noruntime`, which the launch measurement covers.

- **Firmware** (`firmware/patches/amd-sev-checked/`, SEV-SNP builds only):
  - FW-1 verifies every QEMU kernel-loader blob against the launch-measured hashes table;
  - FW-2 refuses any fallback boot after the measured direct boot;
  - FW-3 loads no option ROM in a confidential guest;
  - FW-4 folds the ACPI tables and the table loader QEMU serves into a transcript and, when the
    measured kernel command line carries `chutes.platform_tables=`, refuses tables whose
    transcript is not one of its values, before any table is installed.
- **Kernel** (`guest-tools/kernel/patches/`, the same nine patches for both lines): user-mode CPUID,
  VMMCALL and RDTSC never reach the host; no kvm-clock, steal time, async page faults or PV EOI;
  AML never maps usable RAM; the guest adopts KVM's identity or none; no forced HPET or host-chosen
  RCBA. `guest-tools/kernel/patches/7.0.0-30.30/README.md` lists the files and functions each
  patch touches.

## What a rebuild proves

A successful rebuild shows that the committed firmware and the declared kernel images are exactly
what the pinned public sources, patches and toolchains produce:

- every SEV-SNP firmware and kernel build runs offline (`--network=none`) in a toolchain image
  named by digest, and that image is itself reproducible from pinned Ubuntu snapshot packages;
- every input (source commit or package digests, patches, build flags, tool versions, toolchain
  image) is in a lock, and the lock is declared only from two equal build records signed by the
  two distinct keys of `builder-keys.json`;
- the build refuses on any difference: a patch hunk that does not apply exactly, a tool version, a
  changed kernel config, or an output digest other than the declared one.

It does not prove more than that. A rebuild trusts the upstream edk2 and Ubuntu kernel sources, and
Ubuntu's compiled toolchain packages (authenticated by the Ubuntu archive key); no second,
independent compiler is used. Both builder keys are Chutes' keys: two equal records are Chutes'
statement that two builds of the same inputs gave the same bytes, not evidence from an independent
party. Your own rebuild is the independent check. The TDX firmware has one unsigned rebuild and no
build lock (`reproduced: false` in its provenance record); `make tdvf-repro` checks its bytes.
This repository computes no launch measurement: it supplies the firmware and kernel bytes that go
into one.

## Build

Docker (able to run privileged containers, with the containerd image store), Git, Python 3 and
cosign. [BUILD.md](BUILD.md) describes every step and its inputs.

```bash
git clone https://github.com/chutesai/chutes-guest-boot && cd chutes-guest-boot
make test                 # the unit tests
make fetch                # edk2 and the kernel source packages and debs, into in/
make toolchain            # the three toolchain images, each checked against the digest its lock names
make firmware-repro       # both SEV-SNP firmware variants, checked against the declared digests
make kernel-repro         # both kernel lines, checked against the declared digests
make tdvf-repro           # the TDX firmware
```

`make firmware-repro` and `make kernel-repro` fail unless every output equals its lock's
`expected_sha256`, and then print the sha256 of each output:

```text
5ad8f261368a1f85110e2ce67d56b2a03962963c7c10d23dcabc8cd05a7aca55  out/firmware-cpu/OVMF.amdsev.fd
9788c5933fdc7d9881ab13f66d7ee8aa1a1f0773ea1003553fd62971e6cfbc60  out/firmware-gpu/OVMF.amdsev.1g.fd
```

The toolchain images are reproducible: `make toolchain` builds the digests the locks name, and
`make toolchain-repro` builds each image twice and compares.

| Image | Lock | Digest |
|---|---|---|
| `chutes-guest-boot/edk2-toolchain` | `firmware/reproduction-lock.amdsev-checked-{cpu,gpu}.json` | `sha256:940317f43a03ddf75f8b37cb5be219a7b182f6a01680d7405b3e4d57fabe5e52` |
| `chutes-guest-boot/kernel-7.0.0-30` | `guest-tools/build-inputs/kernel-7.0.0-30.30.json` | `sha256:a0af03a29aafdbb9ecbdb90460d6f3ac4f5c31880fbb21f9b0721c531e3dfd39` |
| `chutes-guest-boot/kernel-hwe-7.0.0-28` | `guest-tools/build-inputs/kernel-hwe-7.0.0-28.28.json` | `sha256:229320cf07381ec205e9ccdc954b5fd4807f2f2645c2aed1cd4891694213e049` |

## Verify

`builder-keys.json` is the builder-key registry (`chutes.release-builder-keys.v1`): the builder id
and P-256 public key of each of the two builders that signed the build records here. Each SEV-SNP
firmware lock and each kernel lock carries two records. A record holds the lock's inputs digest
(the sha256 of the lock's canonical JSON without `status`, `expected_sha256` and `records`), the
output's sha256, the sha256 of the builder's public key and the builder's cosign signature. The
firmware's `.provenance.json` repeats its lock's records.

This checks, without building, that both records of each lock were made over the lock's inputs,
agree on its declared output and verify under two distinct keys of the registry (cosign on
`PATH`):

```bash
python3 - <<'EOF'
import json, sys
from pathlib import Path
sys.path.insert(0, "guest-tools/scripts")
import reproduction_contract as contract
keys = contract.load_builder_keys(Path("builder-keys.json"))
for artifact, lock in [("firmware", "firmware/reproduction-lock.amdsev-checked-cpu.json"),
                       ("firmware", "firmware/reproduction-lock.amdsev-checked-gpu.json"),
                       ("kernel", "guest-tools/build-inputs/kernel-7.0.0-30.30.json"),
                       ("kernel", "guest-tools/build-inputs/kernel-hwe-7.0.0-28.28.json")]:
    data = json.loads(Path(lock).read_text())
    output = contract.verify_artifact_declaration(
        data, data["records"], artifact=artifact, builder_keys=keys)
    assert output == data["expected_sha256"]
    print(output, lock)
EOF
```

```text
5ad8f261368a1f85110e2ce67d56b2a03962963c7c10d23dcabc8cd05a7aca55 firmware/reproduction-lock.amdsev-checked-cpu.json
9788c5933fdc7d9881ab13f66d7ee8aa1a1f0773ea1003553fd62971e6cfbc60 firmware/reproduction-lock.amdsev-checked-gpu.json
94d4efd4fca2f9812d6fa18fb6bb8928da0534f6e59f547ce363680377543969 guest-tools/build-inputs/kernel-7.0.0-30.30.json
c6b8ad3122724d8e8f90bed69ea6e29fce5d1c5f73c8845c6d61eadb50465ac6 guest-tools/build-inputs/kernel-hwe-7.0.0-28.28.json
```

With `CHUTES_RELEASE_BUILDER_KEYS=builder-keys.json` in the environment, `make firmware-repro` and
`make kernel-repro` make the same check before they build ([BUILD.md](BUILD.md#locks-and-records)).

## Layout

| Path | Contents |
|---|---|
| `builder-keys.json` | the builder-key registry: the public keys that signed the build records |
| `firmware/` | the three OVMF files with their records, the SEV-SNP locks, the firmware recipe (`build-reproducible.py`, `build-firmware.sh`) and its two in-build checks (`platform_guard_vectors.py`, `scan-fwcfg-names.py`) |
| `firmware/patches/amd-sev-checked/` | FW-1 to FW-4 |
| `firmware/tdvf-rebuild/` | the TDX firmware rebuild |
| `guest-tools/kernel/` | the kernel recipe, the two kernel toolchain Dockerfiles and the patches of each line |
| `guest-tools/build-inputs/` | the two kernel locks |
| `guest-tools/scripts/reproduction_contract.py` | the lock and build-record grammar |
| `scripts/` | input fetching, the toolchain image build, the cosign install and test helpers |
| `tests/` | the unit tests (`make test`) |
| `LICENSE`, `NOTICE`, `LICENSES/` | the licence, the parts under other licences, and their texts |

## Licence

[PolyForm Shield 1.0.0](https://polyformproject.org/licenses/shield/1.0.0) (`LICENSE`): any use,
including commercial, except providing a product that competes with Chutes. The parts that change
or contain other projects keep their licence: the edk2 patches (`firmware/patches/amd-sev-checked/`)
and the firmware files, which are edk2 builds, are BSD-2-Clause-Patent, and the firmware also
contains OpenSSL (Apache-2.0); the kernel patches (`guest-tools/kernel/patches/`) are
GPL-2.0-only. `NOTICE` lists them and `LICENSES/` holds their texts.
