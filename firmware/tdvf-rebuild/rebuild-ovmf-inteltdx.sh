#!/usr/bin/env bash
# Rebuild the TDX guest firmware OVMF.inteltdx.fd from source and check it byte for byte.
#
#   expected sha256  01731a86fa3665caccaa4a1906cdd9276b0a53fc5921dbcc70970219ac942169  (4194304 bytes)
#   source           https://github.com/tianocore/edk2 tag edk2-stable202605
#                    = commit b03a21a63e3bd001f52c527e5a57feddb53a690b, submodules pinned below
#   platform         OvmfPkg/IntelTdx/IntelTdxX64.dsc, -a X64 -t GCC -b RELEASE, no extra -D/--pcd
#   toolchain        Ubuntu 24.04 (noble) from snapshot.ubuntu.com/ubuntu/20260620T000000Z:
#                    gcc-13 13.3.0-6ubuntu2~24.04.1, binutils 2.42-4ubuntu2.10, nasm 2.16.01-1build1,
#                    acpica-tools 20230628-1, make 4.3-4.1build2, python3 3.12
#
# Usage:
#   ./rebuild-ovmf-inteltdx.sh [OUTDIR]
#       Rootless. Needs bash, curl, tar, sha256sum, bwrap (bubblewrap) and unprivileged user
#       namespaces. Builds an Ubuntu 24.04 sysroot from the pinned ubuntu-base tarball under
#       $WORK (default ./tdvf-rebuild-work, about 4 GB at peak), builds inside it, and deletes it
#       unless KEEP=1.
#   ./rebuild-ovmf-inteltdx.sh inside [OUTDIR]
#       Run as root inside a fresh Ubuntu 24.04 container or VM. The same pinned base as the
#       rootless mode, as a container image:
#         curl -fLO <BASE_URL below>; echo "<BASE_SHA256>  ubuntu-base-24.04.4-base-amd64.tar.gz" | sha256sum -c
#         docker import ubuntu-base-24.04.4-base-amd64.tar.gz tdvf-noble-base
#         docker run --rm -v "$PWD:/kit:ro" -v "$PWD/out:/out" tdvf-noble-base bash /kit/rebuild-ovmf-inteltdx.sh inside /out
#
# Exit 0 and "REPRODUCED" only when the rebuilt file has the expected sha256. Both modes take
# 10-25 minutes, mostly downloads (about 1 GB: edk2 with submodules, ~130 MB of packages); the
# compile itself is about one minute on 32 cores.
set -euo pipefail

EXPECTED_SHA256=01731a86fa3665caccaa4a1906cdd9276b0a53fc5921dbcc70970219ac942169
EDK2_URL=https://github.com/tianocore/edk2.git
EDK2_TAG=edk2-stable202605
EDK2_COMMIT=b03a21a63e3bd001f52c527e5a57feddb53a690b
SNAPSHOT=20260620T000000Z
BASE_URL=https://cdimage.ubuntu.com/ubuntu-base/releases/24.04/release/ubuntu-base-24.04.4-base-amd64.tar.gz
BASE_SHA256=c1e67ef7b17a6300e136118bd1dc04725009cb376c1aad10abcf8cd453628d58
# The build directory of the SEV-SNP firmware recipe; the output does not depend on it.
EDK2_DIR=/tmp/edk2-tdvf-build
TOOLCHAIN=(
  "gcc-13=13.3.0-6ubuntu2~24.04.1"
  "cpp-13=13.3.0-6ubuntu2~24.04.1"
  "g++-13=13.3.0-6ubuntu2~24.04.1"
  "binutils=2.42-4ubuntu2.10"
  "nasm=2.16.01-1build1"
  "acpica-tools=20230628-1"
  "make=4.3-4.1build2"
)
# `git submodule status --recursive` of the tag ("-" = not initialised; upstream sets update=none).
EXPECTED_SUBMODULES='e230f474b87134e8c6c85b630084c612057f253e BaseTools/Source/C/BrotliCompress/brotli
0bebf8b8c7f07abe3571ded48a11aa907a1ffb20 CryptoPkg/Library/MbedTlsLib/mbedtls
dff9da04438d712f7647fd995bc90fadd0c0e2ce CryptoPkg/Library/MbedTlsLib/mbedtls/framework
aea7aaf2abb04789f5868cbabec406ea43aa84bf CryptoPkg/Library/OpensslLib/openssl
7ab6a55cfe471267d61e4d28ba43d41defcd87e0 CryptoPkg/Library/OpensslLib/openssl/cloudflare-quiche
f1c75347daa2ea81a941e953f2263e0a4d970c8d CryptoPkg/Library/OpensslLib/openssl/cloudflare-quiche/quiche/deps/boringssl
ce771805c094d098c25a218bc8e9f7344eccbc5a CryptoPkg/Library/OpensslLib/openssl/fuzz/corpora
74b1f4fddbc2d6de969815b1992ddc1ae7c643fe CryptoPkg/Library/OpensslLib/openssl/gost-engine
0b445c73ae1e87577430c6884cdeeca1afa36dbd CryptoPkg/Library/OpensslLib/openssl/gost-engine/libprov
784c38f50e70a739400cdd3f2620bac2e2788e6c CryptoPkg/Library/OpensslLib/openssl/krb5
7bc597c04b534ddea9b6654481deb31ded8e1bbc CryptoPkg/Library/OpensslLib/openssl/oqs-provider
898b1079d95453dc5d0f378dd15a75b99252caf3 CryptoPkg/Library/OpensslLib/openssl/pkcs11-provider
ea9666903c109a8e88a37eb1c60d4e98f01f0299 CryptoPkg/Library/OpensslLib/openssl/pkcs11-provider/python-ecdsa
32fcb0d8e78fd9ffc4568d11ba5916936a46af8c CryptoPkg/Library/OpensslLib/openssl/pkcs11-provider/tlsfuzzer
4e16574d7c52f17c81c3f5e0aa547776a67fdf8e CryptoPkg/Library/OpensslLib/openssl/pkcs11-provider/tlslite-ng
7e33b0e7739d633c77b8c478620167f693ed13f4 CryptoPkg/Library/OpensslLib/openssl/pyca-cryptography
4096fa01715929e08b97e73f3173aee9d57f2a3f CryptoPkg/Library/OpensslLib/openssl/python-ecdsa
61f45d9701294fd87ef92d2a7e3dfb076653a562 CryptoPkg/Library/OpensslLib/openssl/tlsfuzzer
77ef321dde1a9e6bcf94d73c80f8789a770d8031 CryptoPkg/Library/OpensslLib/openssl/tlslite-ng
2196000605e45d91097147c9c71f26b72af58003 CryptoPkg/Library/OpensslLib/openssl/wycheproof
e230f474b87134e8c6c85b630084c612057f253e MdeModulePkg/Library/BrotliCustomDecompressLib/brotli
4ef89209a239c1aea328cf13c05a2807e5c146d1 MdeModulePkg/Universal/RegularExpressionDxe/oniguruma
cfff805481bdea27f900c32698171286542b8d3c MdePkg/Library/BaseFdtLib/libfdt
370b5944c046bab043dd8b133727b2135af7747a MdePkg/Library/MipiSysTLib/mipisyst
a6f06bf2fd3b832822cd4e9e554b7d47f32ec084 MdePkg/Library/MipiSysTLib/mipisyst/external/googletest
c53fdab93af76106b963216d85897614b996f8b6 MdePkg/Library/MipiSysTLib/mipisyst/external/pugixml
e9ebfa7e77a6bee77df44e096b100e7131044059 RedfishPkg/Library/JsonLib/jansson
1be116c7b7713fa9003e1bd53b53a34758549eb9 SecurityPkg/DeviceSecurity/SpdmLib/libspdm
107ea89daaefb9867ea9121002fbbdf926780e98 SecurityPkg/DeviceSecurity/SpdmLib/libspdm/os_stub/mbedtlslib/mbedtls
94599c0e3b5036e086446a51a3f79640f70f22f6 SecurityPkg/DeviceSecurity/SpdmLib/libspdm/os_stub/mbedtlslib/mbedtls/framework
9cff14fd97814baf8a9a07d8447960a64d616ada SecurityPkg/DeviceSecurity/SpdmLib/libspdm/os_stub/openssllib/openssl
2a8a5e0ecaa3e3d6f4ec722a49aa72476755c2b7 SecurityPkg/DeviceSecurity/SpdmLib/libspdm/os_stub/openssllib/openssl/gost-engine
8a126e09547630ef900177625626b6156052f0ee SecurityPkg/DeviceSecurity/SpdmLib/libspdm/os_stub/openssllib/openssl/gost-engine/libprov
aa9b4a2a64046afd2fab7cb49c346295874a5fb6 SecurityPkg/DeviceSecurity/SpdmLib/libspdm/os_stub/openssllib/openssl/krb5
7e33b0e7739d633c77b8c478620167f693ed13f4 SecurityPkg/DeviceSecurity/SpdmLib/libspdm/os_stub/openssllib/openssl/pyca-cryptography
2196000605e45d91097147c9c71f26b72af58003 SecurityPkg/DeviceSecurity/SpdmLib/libspdm/os_stub/openssllib/openssl/wycheproof
a01cc69ee9536f90e57c61a198f2d1944d3d4313 SecurityPkg/DeviceSecurity/SpdmLib/libspdm/unit_test/cmockalib/cmocka
bc29a21d44b01396223c152a4834e52318591770 TcgTpmPkg/Library/TpmLib/TPM
-9c87f979a7f1d3a6d786b260653d566c1d31a1c4 TcgTpmPkg/Library/TpmLib/TPM/external/wolfssl
1cc9cde3448cdd2e000886a26acf1caac2db7cf1 UnitTestFrameworkPkg/Library/CmockaLib/cmocka
86add13493e5c881d7e4ba77fb91c1f57752b3a4 UnitTestFrameworkPkg/Library/GoogleTestLib/googletest
83d4e1ebef3588fae48b69a7352cc21801cb70bc UnitTestFrameworkPkg/Library/SubhookLib/subhook'

die() { echo "ERROR: $*" >&2; exit 1; }

inside() {
  # Runs as (namespace) root in a fresh Ubuntu 24.04 root filesystem.
  local outdir=${1:-/out}
  mkdir -p "$outdir"
  . /etc/os-release
  [[ "${VERSION_CODENAME:-}" == noble ]] || die "inside mode needs Ubuntu 24.04 (noble), found ${PRETTY_NAME:-unknown}"
  export DEBIAN_FRONTEND=noninteractive LANG=C.UTF-8 LC_ALL=C.UTF-8
  rm -f /etc/apt/sources.list /etc/apt/sources.list.d/*
  for s in noble noble-updates noble-security; do
    echo "deb [signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg] https://snapshot.ubuntu.com/ubuntu/$SNAPSHOT $s main universe"
  done > /etc/apt/sources.list
  {
    echo 'APT::Sandbox::User "root";'
    echo 'APT::Install-Recommends "false";'
    echo 'Acquire::Retries "5";'
    if [[ ! -s /etc/ssl/certs/ca-certificates.crt ]]; then
      # A bare container has no CA bundle yet. Package integrity does not rest on TLS: the
      # snapshot's InRelease is verified with ubuntu-archive-keyring and chains to every package.
      echo 'Acquire::https::snapshot.ubuntu.com::Verify-Peer "false";'
      echo 'Acquire::https::snapshot.ubuntu.com::Verify-Host "false";'
    fi
  } > /etc/apt/apt.conf.d/99tdvf-rebuild
  # Every package at the snapshot's version, also when the base is newer than the snapshot.
  printf 'Package: *\nPin: origin "snapshot.ubuntu.com"\nPin-Priority: 1001\n' > /etc/apt/preferences.d/99tdvf-snapshot
  local extra=(ca-certificates)
  [[ "${ROOTLESS:-0}" == 1 ]] && extra=()   # the host CA bundle is bind-mounted read-only
  apt-get update
  apt-get -y --allow-downgrades dist-upgrade
  apt-get install -y --allow-downgrades "${TOOLCHAIN[@]}" gcc g++ build-essential uuid-dev python3 python-is-python3 git "${extra[@]}"
  local spec pkg ver have
  for spec in "${TOOLCHAIN[@]}"; do
    pkg=${spec%%=*}; ver=${spec#*=}
    have=$(dpkg-query -W -f='${Version}' "$pkg")
    [[ "$have" == "$ver" ]] || die "$pkg is $have, expected $ver"
  done
  dpkg-query -W -f='${Package}=${Version}\n' > "$outdir/dpkg-versions.txt"

  mkdir -p "$EDK2_DIR"
  [[ -z "$(ls -A "$EDK2_DIR")" ]] || die "$EDK2_DIR is not empty"
  git clone --depth 1 --branch "$EDK2_TAG" "$EDK2_URL" "$EDK2_DIR"
  [[ "$(git -C "$EDK2_DIR" rev-parse HEAD)" == "$EDK2_COMMIT" ]] || die "tag $EDK2_TAG is not $EDK2_COMMIT"
  git -C "$EDK2_DIR" submodule update --init --recursive --depth 1
  diff <(echo "$EXPECTED_SUBMODULES") <(git -C "$EDK2_DIR" submodule status --recursive | awk '{print $1" "$2}') \
    || die "submodule commits differ from the pinned list"

  cd "$EDK2_DIR"
  make -C BaseTools -j"$(nproc)" > "$outdir/basetools.log" 2>&1 || { tail -40 "$outdir/basetools.log"; die "BaseTools build failed"; }
  export PYTHON_COMMAND=python3
  set --   # edksetup.sh parses "$@"; give it none
  set +u; source ./edksetup.sh; set -u
  build -p OvmfPkg/IntelTdx/IntelTdxX64.dsc -a X64 -t GCC -b RELEASE > "$outdir/build.log" 2>&1 \
    || { tail -40 "$outdir/build.log"; die "edk2 build failed"; }
  cp Build/IntelTdx/RELEASE_GCC/FV/OVMF.fd "$outdir/OVMF.inteltdx.fd"
  local got
  got=$(sha256sum "$outdir/OVMF.inteltdx.fd" | awk '{print $1}')
  echo "gcc: $(gcc --version | head -1)"
  echo "rebuilt sha256:  $got"
  echo "expected sha256: $EXPECTED_SHA256"
  if [[ "$got" == "$EXPECTED_SHA256" ]]; then
    echo "REPRODUCED OVMF.inteltdx.fd from $EDK2_TAG ($EDK2_COMMIT)"
  else
    echo "MISMATCH OVMF.inteltdx.fd"; exit 1
  fi
}

rootless() {
  local outdir=${1:-$PWD/tdvf-rebuild-out}
  local work=${WORK:-$PWD/tdvf-rebuild-work}
  for t in bwrap curl tar sha256sum; do command -v "$t" > /dev/null || die "missing $t"; done
  local ca
  for ca in /etc/ssl/certs/ca-certificates.crt /etc/pki/tls/certs/ca-bundle.crt /etc/ssl/cert.pem ""; do
    [[ -n "$ca" && -s "$ca" ]] && break
  done
  [[ -n "$ca" ]] || die "no CA bundle found on this host"
  mkdir -p "$work" "$outdir"
  outdir=$(cd "$outdir" && pwd); work=$(cd "$work" && pwd)
  local sys=$work/sysroot src=$work/edk2
  [[ ! -e "$sys" && ! -e "$src" ]] || die "$work already holds a sysroot or tree; remove it first"
  curl -fsSL -o "$work/base.tar.gz" "$BASE_URL"
  echo "$BASE_SHA256  $work/base.tar.gz" | sha256sum -c - > /dev/null || die "ubuntu-base tarball hash mismatch"
  mkdir -p "$sys" "$src"
  tar -C "$sys" -xzf "$work/base.tar.gz" --exclude='./dev/*' --no-same-owner
  rm -f "$work/base.tar.gz" "$sys/etc/resolv.conf"
  : > "$sys/etc/resolv.conf"; mkdir -p "$sys/etc/ssl/certs"; : > "$sys/etc/ssl/certs/ca-certificates.crt"
  install -m 0755 "$0" "$sys/rebuild-ovmf-inteltdx.sh"
  local rc=0
  bwrap --bind "$sys" / --dev /dev --proc /proc --tmpfs /tmp \
    --bind "$src" "$EDK2_DIR" --bind "$outdir" /out \
    --ro-bind /etc/resolv.conf /etc/resolv.conf --ro-bind "$ca" /etc/ssl/certs/ca-certificates.crt \
    --unshare-all --share-net --uid 0 --gid 0 --die-with-parent --clearenv \
    --setenv PATH /usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    --setenv HOME /root --setenv ROOTLESS 1 \
    /bin/bash /rebuild-ovmf-inteltdx.sh inside /out || rc=$?
  if [[ "${KEEP:-0}" != 1 ]]; then rm -rf "$sys" "$src"; rmdir "$work" 2> /dev/null || true; fi
  return $rc
}

case "${1:-}" in
  inside) shift; inside "$@" ;;
  -h|--help) awk 'NR > 1 && /^#/ { print; next } NR > 1 { exit }' "$0" ;;
  *) rootless "$@" ;;
esac
