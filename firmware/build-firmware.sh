#!/usr/bin/env bash
set -euo pipefail

# Build one variant of the checking SEV-SNP firmware (FW-1 to FW-4).
#
# Usage:
#   ./build-firmware.sh --amd-sev-checked cpu|gpu [--mode record|declare|reproduce] [...]
#       cpu is firmware/OVMF.amdsev.fd, gpu is firmware/OVMF.amdsev.1g.fd
#
# The TDX firmware firmware/OVMF.inteltdx.fd is rebuilt by tdvf-rebuild/rebuild-ovmf-inteltdx.sh
# (make tdvf-repro).

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
EDK2_DIR="${EDK2_DIR:-/tmp/edk2-tdvf-build}"

# The checking SEV-SNP firmware comes only from the locked, offline amd-sev-checked recipe:
# build-reproducible.py copies the clean edk2 checkout into EDK2_DIR inside the digest-pinned
# toolchain container, applies the four patches and the variant's deviations to that copy, and
# records (--mode record), declares (--mode declare, from two equal records of two registered
# builder keys) or reproduces (the default) the variant. Reproduce refuses an undeclared lock
# before any build; record and declare refuse a declared one. Nothing on this path installs
# packages.
if [[ "${1:-}" == "--amd-sev-checked" ]]; then
    VARIANT="${2:-}"
    case "$VARIANT" in
        cpu|gpu) ;;
        *) echo "--amd-sev-checked takes a variant: cpu or gpu"; exit 1 ;;
    esac
    shift 2
    exec python3 "$SCRIPT_DIR/build-reproducible.py" --recipe amd-sev-checked \
      --lock "${CHUTES_FIRMWARE_BUILD_LOCK_AMDSEV_CHECKED:-$SCRIPT_DIR/reproduction-lock.amdsev-checked-$VARIANT.json}" \
      --source "$EDK2_DIR" --output "${CHUTES_FIRMWARE_OUTPUT:-$SCRIPT_DIR/amd-sev-checked-$VARIANT.out}" "$@"
fi

usage() {
    echo "Usage: $0 --amd-sev-checked cpu|gpu [--mode MODE] [ARGS...]"
    echo ""
    echo "  Builds one variant of the checking SEV-SNP firmware (FW-1 to FW-4) through the"
    echo "  locked offline amd-sev-checked recipe; the remaining arguments go to"
    echo "  build-reproducible.py. 'make tdvf-repro' rebuilds firmware/OVMF.inteltdx.fd."
    echo ""
    echo "Environment:"
    echo "  EDK2_DIR        The clean edk2 checkout (default: /tmp/edk2-tdvf-build)"
    echo "  CHUTES_FIRMWARE_BUILD_LOCK_AMDSEV_CHECKED"
    echo "                  The lock (default: reproduction-lock.amdsev-checked-VARIANT.json)"
    echo "  CHUTES_FIRMWARE_OUTPUT"
    echo "                  The output directory (default: amd-sev-checked-VARIANT.out)"
}

case "${1:-}" in
    --help|-h) usage; exit 0 ;;
    "") usage; exit 1 ;;
    *) echo "Unknown argument: $1"; exit 1 ;;
esac
