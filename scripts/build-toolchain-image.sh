#!/usr/bin/env bash
# Reproducible build of one toolchain image.
#
#   scripts/build-toolchain-image.sh [--context DIR] [--name NAME | --lock LOCK] [--load]
#                                    DOCKERFILE OUT_DIR
#
# The build arguments are DOCKERFILE.args (NAME=VALUE lines; # starts a comment), including
# SOURCE_DATE_EPOCH. BuildKit, pinned by digest, runs daemonless in a privileged container with no
# cache and writes an OCI archive with rewrite-timestamp, so two builders get the same manifest
# digest. The build context is an empty directory unless --context names one; its files are
# copied with modes 0644/0755 and SOURCE_DATE_EPOCH as their time.
#
# Writes OUT_DIR/image.tar and OUT_DIR/digest and prints the digest. With --lock, the digest must
# equal the digest of the lock's container_image, and the image name is the lock's. With --load,
# the archive is loaded into Docker under that name (or --name), so build-reproducible.py runs it
# by digest with --pull=never. Loading needs Docker's containerd image store, which keeps the
# manifest digest of a loaded image.
set -euo pipefail

BUILDKIT_IMAGE=moby/buildkit@sha256:de10faf919fc71ba4eb1dd7bd6449566d012b0c9436b1c61bfee21d621b009aa
usage() {
  echo "usage: build-toolchain-image.sh [--context DIR] [--name NAME | --lock LOCK] [--load] DOCKERFILE OUT_DIR" >&2
  exit 2
}
context=
lock=
name=
load=0
while [ $# -gt 0 ]; do
  case $1 in
  --context)
    [ $# -ge 2 ] || usage
    context=$2
    shift 2
    ;;
  --lock)
    [ $# -ge 2 ] || usage
    lock=$2
    shift 2
    ;;
  --name)
    [ $# -ge 2 ] || usage
    name=$2
    shift 2
    ;;
  --load)
    load=1
    shift
    ;;
  --) shift; break ;;
  -*) usage ;;
  *) break ;;
  esac
done
[ $# -eq 2 ] || usage
dockerfile=$1
out=$2
[ -z "$lock" ] || [ -z "$name" ] || usage
[ -f "$dockerfile" ] || { echo "no Dockerfile $dockerfile" >&2; exit 2; }
[ -f "$dockerfile.args" ] || { echo "no build arguments $dockerfile.args" >&2; exit 2; }

expected=
if [ -n "$lock" ]; then
  expected=$(python3 -I -c '
import json, re, sys
image = json.load(open(sys.argv[1]))["container_image"]
if not re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", image):
    sys.exit(f"{sys.argv[1]}: container_image is not one image digest: {image!r}")
print(image)' "$lock")
  name=${expected%@*}
fi
[ "$load" = 0 ] || [ -n "$name" ] || usage
if [ -n "$name" ]; then
  [[ $name =~ ^[a-z0-9][a-z0-9._/-]*$ ]] || { echo "not an image name: $name" >&2; exit 2; }
fi

build_args=()
while IFS= read -r line || [ -n "$line" ]; do
  case $line in
  '' | '#'*) continue ;;
  esac
  [[ $line =~ ^[A-Z][A-Z0-9_]*=[^[:space:]]+$ ]] || {
    echo "$dockerfile.args: not NAME=VALUE: $line" >&2
    exit 2
  }
  build_args+=(--opt "build-arg:$line")
done < "$dockerfile.args"
epoch=$(sed -n 's/^SOURCE_DATE_EPOCH=//p' "$dockerfile.args")
[[ $epoch =~ ^[1-9][0-9]*$ ]] || {
  echo "$dockerfile.args: SOURCE_DATE_EPOCH is required" >&2
  exit 2
}

mkdir -p "$out"
out=$(cd "$out" && pwd)
dfdir=$(cd "$(dirname "$dockerfile")" && pwd)
work=$(mktemp -d "${TMPDIR:-/var/tmp}/toolchain-build.XXXXXX")
trap 'rm -rf "$work"' EXIT
# The context is copied with fixed modes and times, so COPY writes the same metadata everywhere.
mkdir "$work/context"
if [ -n "$context" ]; then
  cp -R "$context/." "$work/context/"
  find "$work/context" -type d -exec chmod 0755 {} + -o -type f -exec chmod 0644 {} +
  find "$work/context" -exec touch -h -d "@$epoch" {} +
fi
name_opt=
[ -z "$name" ] || name_opt=",name=$name"

rm -f "$out/image.tar" "$out/digest"
docker run --rm --privileged \
  -v "$work/context:/ctx:ro" -v "$dfdir:/dockerfile:ro" -v "$out:/out" \
  --entrypoint buildctl-daemonless.sh "$BUILDKIT_IMAGE" \
  build --frontend dockerfile.v0 \
  --local context=/ctx --local dockerfile=/dockerfile \
  --opt filename="$(basename "$dockerfile")" \
  --opt platform=linux/amd64 \
  "${build_args[@]}" \
  --no-cache \
  --output "type=oci,dest=/out/image.tar,rewrite-timestamp=true,oci-mediatypes=true$name_opt"

digest=$(tar -xOf "$out/image.tar" index.json |
  python3 -I -c 'import json, sys; m = json.load(sys.stdin)["manifests"]; assert len(m) == 1, m; print(m[0]["digest"])')
echo "$digest" > "$out/digest"
echo "$digest"
if [ -n "$expected" ] && [ "$digest" != "sha256:${expected##*@sha256:}" ]; then
  echo "$dockerfile built $digest; $lock names $expected" >&2
  exit 1
fi
if [ "$load" = 1 ]; then
  docker load -i "$out/image.tar" > /dev/null
  docker image inspect --format '{{.Id}}' "$name@$digest" > /dev/null || {
    echo "Docker does not resolve $name@$digest after the load (is the containerd image store on?)" >&2
    exit 1
  }
  echo "loaded $name@$digest"
fi
