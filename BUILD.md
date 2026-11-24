# Building and testing

## Requirements

- Git, Python 3.12 (`python3 -m venv`), curl and a C compiler (`gcc`, or `CC`; one test compiles the
  platform-table guard's C core).
- [cosign](https://github.com/sigstore/cosign) on `PATH` (the tests sign and verify throwaway
  build records with it).
- For the rebuilds: Docker that can run privileged containers, with the containerd image store
  (`docker info` shows `io.containerd.snapshotter.v1`), and network access to Docker Hub (the
  pinned `ubuntu` base images and `moby/buildkit`), snapshot.ubuntu.com and GitHub (edk2). Every
  SEV-SNP firmware and kernel build runs in its toolchain image with `--network=none`.

## Tests

```bash
make test
```

`make test` checks the copied files against `scripts/copies.sha256`, creates `.venv` from
`requirements-test.txt` (every package pinned with its sha256 digests) and runs `tests/`;
`scripts/no_skips.py` fails the run if any test is skipped. The tests cover the locks and records,
the recipes' refusals, the patch sets (which files and functions each patch touches), the
platform-table guard's C core against its transcript vectors, the fw_cfg name list and the
Dockerfiles. They never start a container.

`make lock` re-resolves `requirements-test.txt` from `requirements-test.in` with `uv`.

## Toolchain images

```bash
make toolchain          # build, check against the locks, load into Docker
make toolchain-repro    # build twice, compare
```

The SEV-SNP firmware and both kernels build inside a toolchain image that their lock names by
digest:

| Dockerfile | Build arguments | Lock |
|---|---|---|
| `firmware/Dockerfile.edk2-toolchain` | `firmware/Dockerfile.edk2-toolchain.args` | both `firmware/reproduction-lock.amdsev-checked-*.json` |
| `guest-tools/kernel/Dockerfile.kernel-7.0.0-30` | `guest-tools/kernel/Dockerfile.kernel-7.0.0-30.args` | `guest-tools/build-inputs/kernel-7.0.0-30.30.json` |
| `guest-tools/kernel/Dockerfile.kernel-hwe-7.0.0-28` | `guest-tools/kernel/Dockerfile.kernel-hwe-7.0.0-28.args` | `guest-tools/build-inputs/kernel-hwe-7.0.0-28.28.json` |

`scripts/build-toolchain-image.sh` builds one image reproducibly:

- **Inputs.** The base image is pinned by digest. Every package comes from snapshot.ubuntu.com at
  the snapshot the Dockerfile names, with apt checking the archive's signed InRelease; the named
  tools are installed at the exact versions in the `.args` file and the rest of their closure is
  fixed by the snapshot. The build context is empty.
- **Time.** `SOURCE_DATE_EPOCH` in the `.args` file is the snapshot time. BuildKit's
  `rewrite-timestamp` sets every file time later than it to it, and sets the image's creation
  time. Files from the packages keep their packaged times, which are earlier.
- **Logs.** The install step removes the files that record when it ran: `/var/log/dpkg.log`,
  `/var/log/alternatives.log`, `/var/log/apt/{history,term}.log`, `/var/log/apt/eipp.log.xz` and
  `/var/cache/ldconfig/aux-cache`.
- **Builder.** BuildKit, pinned by digest, runs daemonless in a privileged container with no cache
  and writes an OCI archive with OCI media types. The manifest digest is the image's identity.

With `--lock`, the script refuses a digest other than the lock's. With `--load`, it loads the
archive into Docker under the lock's name (for example `chutes-guest-boot/edk2-toolchain`), and
the recipes run `docker run --pull=never <name>@sha256:<digest>`: nothing is pulled, and only the
image with that digest runs.

## SEV-SNP firmware

```bash
make fetch              # edk2 edk2-stable202605 with its submodules into in/edk2
make toolchain
make firmware-repro
```

`firmware/build-reproducible.py --recipe amd-sev-checked --mode reproduce --lock LOCK --source
in/edk2 --output DIR` builds one variant and refuses unless the output equals the lock's
`expected_sha256`:

- the checkout must be clean, at the lock's `edk2_commit`, with exactly the lock's recursive
  submodule status;
- the checkout is copied into `/tmp/edk2-tdvf-build` inside the container (module paths are
  embedded in the image), the four patches are applied with an exact-context applier (no fuzz, no
  offset, no path outside each patch's named set), then the variant's deviations;
- every tool version in the lock's `tool_versions` is checked inside the container first;
- the build uses the lock's `build_flags` (`-D SDCARD_ENABLE=FALSE`) and `SOURCE_DATE_EPOCH`;
- after the build, still inside the container, the patched platform-table guard core is compiled
  and run over `tests/fixtures/snp_platform_transcript_vectors_v1.json`
  (`firmware/platform_guard_vectors.py`), and the build report's fw_cfg names are checked against
  `firmware/amd-sev-checked-fwcfg-names.json` (`firmware/scan-fwcfg-names.py`).

`firmware/build-firmware.sh --amd-sev-checked cpu|gpu [ARGS]` is the same recipe.

## Kernels

```bash
make fetch              # the source packages and debs of scripts/inputs.list into in/kernel-{30,28}
make toolchain
make kernel-repro
```

Each line takes two steps, both in the line's toolchain image with `--network=none`:

1. `guest-tools/kernel/build-reproducible.py --mode inputs` unpacks Ubuntu's official
   `linux-modules` and signed `linux-image` debs and writes the official config and the module
   signing certificate embedded in the official kernel.
2. `--mode reproduce` checks those two files against the lock's `config_sha256` and
   `signing_cert_sha256`, unpacks the source package (checked against the lock's `source`), applies
   the nine patches with the exact-context applier, checks every toolchain identity the official
   config records, requires `olddefconfig` to leave the official config unchanged except
   `CONFIG_MODULE_ALLOW_BTF_MISMATCH=y`, builds the bzImage with the lock's `kbuild` values and
   `SOURCE_DATE_EPOCH`, checks the release strings and that the embedded module certificate is
   the official one (so Ubuntu's signed modules load), and refuses unless the bzImage equals the
   lock's `expected_sha256`.

## TDX firmware

```bash
make tdvf-repro
```

`firmware/tdvf-rebuild/rebuild-ovmf-inteltdx.sh` rebuilds `firmware/OVMF.inteltdx.fd` from the
edk2 tag with the Ubuntu 24.04 toolchain from a fixed snapshot, rootless (bubblewrap), and prints
`REPRODUCED` only on an exact match. `firmware/tdvf-rebuild/README.md` lists its inputs. In an
Ubuntu 24.04 container, run `rebuild-ovmf-inteltdx.sh inside OUT_DIR` instead (no bubblewrap).

## Locks and records

A lock (`chutes.firmware-build-lock.v1`, `chutes.kernel-build-lock.v1`) lists every input of one
build. Its inputs digest is the sha256 of its canonical JSON without `status`, `expected_sha256`
and `records` (`guest-tools/scripts/reproduction_contract.py`, `artifact_inputs_sha256`).

- `--mode record` takes a lock with `status: not-declared` and no records, builds, and writes the
  output and a build record signed with the builder's cosign key (`--signing-key`,
  `--builder-public-key`): `artifact`, the variant or line, `inputs_sha256`, `output_sha256`,
  `builder_public_key_sha256` and `signature`.
- `--mode declare` takes two records of two distinct keys of a builder-key registry
  (`--builder-keys`) with the same inputs and output, and writes the declared lock:
  `status: declared`, `expected_sha256` and both records.
- `--mode reproduce` takes a declared lock; with a registry it verifies both records' signatures
  before it builds.

A builder-key registry (`chutes.release-builder-keys.v1`) is canonical JSON listing 2 to 16
builders, each a `builder_id` and a P-256 `public_key_pem`. `builder-keys.json` is the registry of
the records committed here. `--builder-keys PATH` names a registry; without it the recipes read
`CHUTES_RELEASE_BUILDER_KEYS`.

Any change to a lock's inputs (a patch, the toolchain image, a build flag) gives a new inputs digest,
so the lock is recorded and declared again; the firmware or kernel bytes may stay the same.

## Shared files

`guest-tools/scripts/reproduction_contract.py` (the lock and record grammar) and
`tests/fixtures/snp_platform_transcript_vectors_v1.json` (the platform-table transcript vectors)
are shared with Chutes' guest image tooling. `scripts/copies.sha256` pins their bytes, so `make
test` fails when either changes without that file.
