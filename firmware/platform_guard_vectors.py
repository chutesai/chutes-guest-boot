#!/usr/bin/env python3
"""Run the platform-table guard's portable C core over the platform-table transcript vectors.

The checking firmware's decision code (FW-4) is a portable C99 core,
``ChutesPlatformTableGuardCore.c`` (patch 0004's new file), behind a thin edk2 shim. This driver
compiles a given core with a given compiler into a temporary shared object outside every tree,
drives it through ``ctypes`` with SHA-384 supplied by a ``hashlib`` callback, and checks every
vector of ``chutes.snp-platform-transcript-vectors.v1``: the transcript ``T`` it folds over each
item set (``T_0`` = 48 zero bytes, ``T_i = SHA-384(T_{i-1} || SHA-384(item_i))``, rendered as 96
lowercase hex) and its decision for each command-line case (``accept``, ``unchecked`` or
``refuse``). The unit tests run it with the host's gcc; the ``amd-sev-checked`` recipe runs it
inside its ``--network=none`` build container, with the container's gcc, over the patched core
before any build record.

Standard library only. Exit 0 when the core agrees on every case, 1 naming each disagreement,
2 when the core cannot be built or loaded (a missing compiler fails, never skips).
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import hashlib
import json
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

VECTORS_SCHEMA = "chutes.snp-platform-transcript-vectors.v1"
ENFORCEMENT = "ovmf-fwcfg-transcript-v1"
TOKEN_KEY = "chutes.platform_tables="
DECISIONS = {0: "accept", 1: "unchecked", 2: "refuse"}
CFLAGS = ("-std=c99", "-Wall", "-Wextra", "-Werror", "-O2", "-fPIC", "-shared")
# int sha384(void *context, const unsigned char *first, unsigned long first_size,
#            const unsigned char *second, unsigned long second_size, unsigned char *digest)
SHA384_FUNCTION = ctypes.CFUNCTYPE(
    ctypes.c_int,
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.c_ulong,
    ctypes.c_void_p,
    ctypes.c_ulong,
    ctypes.c_void_p,
)


class CoreError(RuntimeError):
    """The core could not be compiled or loaded."""


def _sha384(context, first, first_size, second, second_size, digest) -> int:
    try:
        hasher = hashlib.sha384()
        if first_size:
            hasher.update(ctypes.string_at(first, first_size))
        if second_size:
            hasher.update(ctypes.string_at(second, second_size))
        ctypes.memmove(digest, hasher.digest(), 48)
        return 1
    except Exception:  # noqa: BLE001 - a failed hash is the core's failure path
        return 0


SHA384_CALLBACK = SHA384_FUNCTION(_sha384)


def item_bytes(item: dict) -> bytes:
    """One vector item, decompressed and checked against its recorded size and digest."""

    data = zlib.decompress(base64.b64decode(item["zlib_base64"], validate=True))
    if len(data) != item["size"] or hashlib.sha256(data).hexdigest() != item["sha256"]:
        raise ValueError(
            f"vector item {item.get('name')!r} differs from its size or sha256"
        )
    return data


def load_vectors(path: Path) -> dict:
    vectors = json.loads(path.read_bytes())
    if (
        not isinstance(vectors, dict)
        or vectors.get("schema") != VECTORS_SCHEMA
        or vectors.get("version") != 1
        or vectors.get("enforcement") != ENFORCEMENT
        or vectors.get("token_key") != TOKEN_KEY
    ):
        raise ValueError(f"{path} is not a {VECTORS_SCHEMA} vector file")
    return vectors


def build_core(cc: str, core: Path, directory: Path) -> Path:
    """Compile ``core`` into a shared object inside ``directory``."""

    shared = directory / "chutes_platform_table_guard_core.so"
    try:
        run = subprocess.run(
            [cc, *CFLAGS, "-o", str(shared), str(core)],
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        raise CoreError(f"C compiler {cc!r} is not usable: {exc}") from exc
    if run.returncode != 0:
        raise CoreError(f"the core does not compile with {cc!r}:\n{run.stderr}")
    return shared


class Core:
    """The compiled core behind its C ABI."""

    def __init__(self, shared: Path):
        try:
            library = ctypes.CDLL(str(shared))
        except OSError as exc:
            raise CoreError(f"the compiled core does not load: {exc}") from exc
        self._library = library
        library.ChutesPtgStateSize.restype = ctypes.c_ulong
        library.ChutesPtgStateSize.argtypes = []
        library.ChutesPtgInit.restype = None
        library.ChutesPtgInit.argtypes = [ctypes.c_void_p]
        library.ChutesPtgExtend.restype = ctypes.c_int
        library.ChutesPtgExtend.argtypes = [
            ctypes.c_void_p,
            SHA384_FUNCTION,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_ulong,
        ]
        library.ChutesPtgItems.restype = ctypes.c_ulong
        library.ChutesPtgItems.argtypes = [ctypes.c_void_p]
        library.ChutesPtgRender.restype = None
        library.ChutesPtgRender.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        library.ChutesPtgDecide.restype = ctypes.c_int
        library.ChutesPtgDecide.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_ulong,
        ]
        self._state_size = int(library.ChutesPtgStateSize())
        if not 0 < self._state_size <= 4096:
            raise CoreError(f"implausible guard state size {self._state_size}")

    def fold(self, items: list[bytes]):
        """Fold the items into a fresh state; returns (state, rendered T, item count)."""

        state = ctypes.create_string_buffer(self._state_size)
        self._library.ChutesPtgInit(state)
        for data in items:
            buffer = ctypes.create_string_buffer(data, len(data))
            self._library.ChutesPtgExtend(
                state, SHA384_CALLBACK, None, buffer, len(data)
            )
        hex_out = ctypes.create_string_buffer(97)
        self._library.ChutesPtgRender(state, hex_out)
        return (
            state,
            hex_out.value.decode("ascii"),
            int(self._library.ChutesPtgItems(state)),
        )

    def decide(self, state, cmdline: bytes) -> str:
        buffer = ctypes.create_string_buffer(cmdline, len(cmdline))
        code = self._library.ChutesPtgDecide(state, buffer, len(cmdline))
        return DECISIONS.get(code, f"invalid({code})")


def check(vectors: dict, core: Core) -> list[str]:
    """Every disagreement of ``core`` with the vectors, by item set and case id."""

    problems = []
    states = {}
    for item_set in vectors["item_sets"]:
        items = [item_bytes(item) for item in item_set["items"]]
        state, transcript, count = core.fold(items)
        states[item_set["id"]] = state
        if transcript != item_set["transcript"]:
            problems.append(
                f"item set {item_set['id']}: transcript {transcript} != "
                f"{item_set['transcript']}"
            )
        if count != len(items):
            problems.append(
                f"item set {item_set['id']}: {count} items folded, not {len(items)}"
            )
    for case in vectors["cases"]:
        decision = core.decide(
            states[case["item_set"]], bytes.fromhex(case["cmdline_hex"])
        )
        if decision != case["decision"]:
            problems.append(f"case {case['id']}: {decision} != {case['decision']}")
    return problems


def run(cc: str, core_path: Path, vectors_path: Path) -> list[str]:
    vectors = load_vectors(vectors_path)
    with tempfile.TemporaryDirectory(prefix="chutes-guard-core-") as scratch:
        core = Core(build_core(cc, core_path, Path(scratch)))
        return check(vectors, core)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--cc", required=True, help="the C compiler (gcc 15 here)")
    parser.add_argument("--core", type=Path, required=True)
    parser.add_argument("--vectors", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        problems = run(args.cc, args.core, args.vectors)
    except CoreError as exc:
        print(f"platform guard core: {exc}", file=sys.stderr)
        return 2
    if problems:
        for problem in problems:
            print(f"platform guard core disagrees: {problem}", file=sys.stderr)
        return 1
    print("platform guard core agrees with every transcript vector")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
