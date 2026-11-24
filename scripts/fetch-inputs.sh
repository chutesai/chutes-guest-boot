#!/usr/bin/env bash
# Fetch the public inputs of the firmware and kernel rebuilds into IN_DIR (default ./in):
#   - every file of scripts/inputs.list (the kernel source packages, the official linux-modules and
#     signed linux-image debs), each checked against its sha256;
#   - edk2 at tag edk2-stable202605 with its submodules, checked against the commit the locks name.
#   scripts/fetch-inputs.sh [IN_DIR]
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
in=${1:-$root/in}
mkdir -p "$in"
while read -r dir sha url; do
  case $dir in '' | '#'*) continue ;; esac
  mkdir -p "$in/$dir"
  file=$in/$dir/$(basename "$url")
  if [ ! -f "$file" ] || [ "$(sha256sum < "$file" | cut -c1-64)" != "$sha" ]; then
    curl -fsSL --retry 5 -o "$file.part" "$url"
    [ "$(sha256sum < "$file.part" | cut -c1-64)" = "$sha" ] || { echo "sha256 mismatch: $url" >&2; exit 1; }
    mv "$file.part" "$file"
  fi
  echo "ok $dir/$(basename "$url")"
done < "$root/scripts/inputs.list"
commit=$(python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1]))["edk2_commit"])' \
  "$root/firmware/reproduction-lock.amdsev-checked-cpu.json")
if [ ! -d "$in/edk2/.git" ]; then
  git clone --quiet --branch edk2-stable202605 https://github.com/tianocore/edk2.git "$in/edk2"
  git -C "$in/edk2" submodule update --quiet --init --recursive
fi
[ "$(git -C "$in/edk2" rev-parse HEAD)" = "$commit" ] || { echo "edk2 is not at $commit" >&2; exit 1; }
echo "ok edk2 $commit"
