#!/usr/bin/env python3
"""Build the SEV-SNP guest firmware offline, only from a complete source and toolchain lock.

The one recipe, ``amd-sev-checked``, builds the checking SEV-SNP firmware: edk2 with the four
patches of ``firmware/patches/amd-sev-checked/`` (FW-1 to FW-4). Variant ``cpu`` builds
``OVMF.amdsev.fd``, variant ``gpu`` builds ``OVMF.amdsev.1g.fd`` (1 GiB page tables); both build
with an empty ``grub.efi``. Locks: ``firmware/reproduction-lock.amdsev-checked-{cpu,gpu}.json``.
The TDX firmware ``OVMF.inteltdx.fd`` is rebuilt by ``firmware/tdvf-rebuild/``.

The recipe:

- The checkout must be clean, at the lock's commit, with a recursive submodule status equal to
  the lock's ``submodules`` list (the tag's one ``update = none`` submodule included).
- Module paths under the build directory are embedded in the firmware, so the checkout is copied
  to ``/tmp/edk2-tdvf-build`` inside the container and every edit is made to that copy. An
  embedded exact-context applier (no ``patch(1)``) applies the patches in order: a hunk whose
  context does not match at its stated lines, or a path outside the patch's named set, refuses.
  The variant's deviations follow.
- The patched DSC must still set ``PcdBootRestrictToFirmware|TRUE``, which FW-2 relies on.
- Both variants build with the locked flags ``-D SDCARD_ENABLE=FALSE`` (removing the SD/MMC stack
  and its host-switchable fw_cfg entry-point override) and never with ``TPM2_ENABLE``.
- After the build, in the same ``--network=none`` container, the patched guard core is compiled
  with the container's gcc and run over the platform-table transcript vectors
  (``platform_guard_vectors.py``), and the build report's fw_cfg names are checked against the
  committed list (``scan-fwcfg-names.py``, under the same flags). Each failure refuses by name and
  writes no record.

``--mode record`` (a lock without ``expected_sha256``) writes only its output directory: the
firmware, the edk2 build report and a build record signed with the builder's cosign key over the
lock's inputs digest. ``--mode declare`` writes the declared lock from two equal records of two
distinct keys of the builder registry. ``--mode reproduce`` (the default) requires the declared
digest. A lock with a missing, extra or ``not-declared`` input refuses before any build.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

LOCK_SCHEMA = "chutes.firmware-build-lock.v1"
RECIPES = ("amd-sev-checked",)
MODES = ("reproduce", "record", "declare")
AMD_SEV_DSC = "OvmfPkg/AmdSev/AmdSevX64.dsc"
# Module paths under the build directory are embedded in the image, so upstream's digest
# needs its default EDK2_DIR.
AMD_SEV_EDK2_DIR = "/tmp/edk2-tdvf-build"
# The gpu variant's two deviations from AmdSevX64.dsc, as exact edits
# (``OVMF.amdsev.1g.fd.provenance.json`` records the same list).
AMD_SEV_DEVIATIONS = (
    {
        "anchor": "[PcdsFixedAtBuild]",
        "edit": "insert-line-after",
        "line": "  gEfiMdeModulePkgTokenSpaceGuid.PcdUse1GPageTable|TRUE",
        "path": AMD_SEV_DSC,
    },
    {"edit": "empty-file", "path": "OvmfPkg/AmdSev/Grub/grub.efi"},
)
# The first deviation (the gpu variant's), applied to the copy inside the container: one line
# after the single [PcdsFixedAtBuild] section header, in the file's own line ending (edk2 keeps
# CRLF).
_AMD_SEV_DSC_EDIT = """\
import sys
path = "OvmfPkg/AmdSev/AmdSevX64.dsc"
with open(path, newline="") as handle:
    dsc = handle.read()
eol = "\\r\\n" if "\\r\\n" in dsc else "\\n"
anchor = "[PcdsFixedAtBuild]" + eol
if dsc.count(anchor) != 1:
    sys.exit("expected exactly one [PcdsFixedAtBuild] section in " + path)
if "PcdUse1GPageTable" in dsc:
    sys.exit(path + " already sets PcdUse1GPageTable")
line = "  gEfiMdeModulePkgTokenSpaceGuid.PcdUse1GPageTable|TRUE"
dsc = dsc.replace(anchor, anchor + line + eol)
with open(path, "w", newline="") as handle:
    handle.write(dsc)
"""

# ---------------------------------------------------------------------------------------------
# The amd-sev-checked recipe.
# ---------------------------------------------------------------------------------------------
AMD_SEV_CHECKED = "amd-sev-checked"
FIRMWARE_DIR = Path(__file__).resolve().parent
REPO_ROOT = FIRMWARE_DIR.parent
# Each variant's exact deviations: ``gpu`` is the pair (1 GiB page tables + the empty
# GRUB), ``cpu`` only the empty GRUB (the CPU firmware has no 1 GiB deviation).
CHECKED_VARIANTS = {
    "cpu": ({"edit": "empty-file", "path": "OvmfPkg/AmdSev/Grub/grub.efi"},),
    "gpu": AMD_SEV_DEVIATIONS,
}
# The committed firmware filenames, which the launch tooling names.
CHECKED_FIRMWARE_FILENAMES = {"cpu": "OVMF.amdsev.fd", "gpu": "OVMF.amdsev.1g.fd"}
# The build flags of both variants, passed to edk2's ``build`` and to the fw_cfg name scan. A
# lock carries exactly this list, so its inputs digest covers it. A command-line define overrides
# the DSC's own DEFINE (BaseTools MetaFileParser ``_Macros`` applies the command-line macros last).
# ``SDCARD_ENABLE=FALSE`` removes SdMmcPciHcDxe -- with its fw_cfg entry-point override
# ``opt/org.tianocore/SDCardSupport`` -- SdDxe and EmmcDxe from the firmware volume
# (OvmfPkg/Include/Dsc/OvmfOptHwComponents.dsc.inc:16-24; default TRUE,
# OvmfOptHwDefines.dsc.inc:10), so that name has no consumer. ``TPM2_ENABLE`` is never set
# (AmdSev's default FALSE, OvmfTpmDefines.dsc.inc:5): with it Tcg2Dxe would consume PlatformPei's
# ``opt/org.tianocode/sp800155evt/<n>`` HOBs (OvmfPkg/PlatformPei/PlatformId.c:119).
CHECKED_BUILD_FLAGS = ("-D", "SDCARD_ENABLE=FALSE")
# The patch set, in application order (paths relative to ``firmware/``), each with the only
# edk2 paths it may touch or create: the applier refuses every other path.
AMD_SEV_CHECKED_PATCHES = (
    (
        "patches/amd-sev-checked/0001-qemu-kernel-loader-verify-every-blob.patch",
        (
            "OvmfPkg/QemuKernelLoaderFsDxe/QemuKernelLoaderFsDxe.c",
            "OvmfPkg/AmdSev/BlobVerifierLibSevHashes/BlobVerifierSevHashes.c",
        ),
    ),
    (
        "patches/amd-sev-checked/0002-bds-no-fallback-after-direct-boot.patch",
        (
            "OvmfPkg/Library/PlatformBootManagerLib/BdsPlatform.c",
            "OvmfPkg/Library/PlatformBootManagerLib/PlatformBootManagerLib.inf",
        ),
    ),
    (
        "patches/amd-sev-checked/0003-no-option-rom-in-cc-guest.patch",
        ("OvmfPkg/IncompatiblePciDeviceSupportDxe/IncompatiblePciDeviceSupport.c",),
    ),
    (
        "patches/amd-sev-checked/0004-snp-acpi-transcript-check.patch",
        (
            "OvmfPkg/Include/Library/ChutesPlatformTableGuardLib.h",
            "OvmfPkg/Library/ChutesPlatformTableGuardLib/ChutesPlatformTableGuardCore.c",
            "OvmfPkg/Library/ChutesPlatformTableGuardLib/ChutesPlatformTableGuardCore.h",
            "OvmfPkg/Library/ChutesPlatformTableGuardLib/ChutesPlatformTableGuardLib.c",
            "OvmfPkg/Library/ChutesPlatformTableGuardLib/ChutesPlatformTableGuardLib.inf",
            "OvmfPkg/Library/AcpiPlatformLib/QemuFwCfgAcpi.c",
            "OvmfPkg/AcpiPlatformDxe/AcpiPlatform.c",
            "OvmfPkg/AmdSev/AmdSevX64.dsc",
        ),
    ),
)
# The portable guard core inside the patched copy (patch 0004's new file).
CHECKED_GUARD_CORE = (
    "OvmfPkg/Library/ChutesPlatformTableGuardLib/ChutesPlatformTableGuardCore.c"
)
AMD_SEV_CHECKED_INPUT_KEYS = frozenset(
    {
        "schema",
        "version",
        "recipe",
        "variant",
        "dsc",
        "edk2_dir",
        "deviations",
        "build_flags",
        "patches",
        "submodules",
        "container_image",
        "edk2_commit",
        "source_date_epoch",
        "tool_versions",
    }
)
# The build-step values of the lock (``not-declared`` until they are filled).
AMD_SEV_CHECKED_BUILD_STEP_KEYS = (
    "container_image",
    "edk2_commit",
    "source_date_epoch",
    "submodules",
    "tool_versions",
)
# Every tool of the toolchain image (firmware/Dockerfile.edk2-toolchain) the build uses, each
# version checked inside the digest-pinned container before the build.
CHECKED_TOOL_COMMANDS = {
    "gcc": ["gcc", "-dumpfullversion"],
    "g++": ["g++", "-dumpfullversion"],
    "make": ["make", "--version"],
    "nasm": ["nasm", "-v"],
    "iasl": ["iasl", "-v"],
    "python3": ["python3", "--version"],
    "python-is-python3": [
        "dpkg-query",
        "--show",
        "--showformat=${Version}",
        "python-is-python3",
    ],
    "uuid-dev": ["dpkg-query", "--show", "--showformat=${Version}", "uuid-dev"],
}
# The edk2 build report beside the firmware (``-y``/``-Y LIBRARY``: no effect on the bytes).
CHECKED_BUILD_REPORT = "build-report.txt"
CHECKED_RECORD_NAME = "firmware-build-record.json"
# The read-only inputs of the two in-build checks and the applier, mounted under /chutes.
CHECKED_MOUNTS = (
    ("/chutes/patches", FIRMWARE_DIR / "patches" / "amd-sev-checked"),
    ("/chutes/platform_guard_vectors.py", FIRMWARE_DIR / "platform_guard_vectors.py"),
    ("/chutes/scan-fwcfg-names.py", FIRMWARE_DIR / "scan-fwcfg-names.py"),
    (
        "/chutes/amd-sev-checked-fwcfg-names.json",
        FIRMWARE_DIR / "amd-sev-checked-fwcfg-names.json",
    ),
    (
        "/chutes/snp_platform_transcript_vectors_v1.json",
        REPO_ROOT / "tests" / "fixtures" / "snp_platform_transcript_vectors_v1.json",
    ),
)
# Exit codes of the in-build checks, mapped to named refusals by main().
GUARD_VECTORS_EXIT = 41
FWCFG_SCAN_EXIT = 42
BOOT_RESTRICT_EXIT = 43
# Before the build, the patched DSC must set PcdBootRestrictToFirmware exactly once, to TRUE:
# FW-2 relies on it, and it keeps the NvVars restore off in an SEV-SNP guest. edk2 keeps CRLF, so
# trailing whitespace is allowed.
BOOT_RESTRICT_PCD_CHECK = (
    f'test "$(grep -c PcdBootRestrictToFirmware {AMD_SEV_DSC})" = 1 && grep -Eq '
    "'^[[:space:]]*gUefiOvmfPkgTokenSpaceGuid[.]PcdBootRestrictToFirmware[|]TRUE"
    f"[[:space:]]*$' {AMD_SEV_DSC} || exit {BOOT_RESTRICT_EXIT}"
)
_SUBMODULE_LINE = re.compile(r"([ +\-U])([0-9a-f]{40}) (\S+)(?: \(.*\))?")

# The exact-context applier, run inside the container on the pristine copy (cwd = EDK2_DIR)
# before any deviation. CHUTES_PATCH_DIR holds the read-only patches, CHUTES_PATCH_PLAN the
# ordered list of {name, sha256, files} the host validated against the lock. A patch is GNU
# unified diff text: free description lines before its first ``--- `` header, then file
# sections (``--- a/<path>``/``--- /dev/null`` and ``+++ b/<path>``) with hunks whose old
# lines must equal the file's lines exactly at the stated position (no fuzz, no offset).
_PATCH_APPLIER = """\
import hashlib
import json
import os
import re
import sys

HUNK = re.compile(rb"@@ -(\\d+)(?:,(\\d+))? \\+(\\d+)(?:,(\\d+))? @@")


def refuse(message):
    sys.exit("amd-sev-checked patch applier: " + message)


def header_path(raw, prefix):
    try:
        text = raw.decode("ascii", "strict")
    except UnicodeDecodeError:
        refuse("non-ASCII file header")
    if text == "/dev/null":
        return None
    if "\\t" in text or not text.startswith(prefix):
        refuse("malformed file header " + repr(text))
    path = text[len(prefix):]
    parts = path.split("/")
    if not path or path.startswith("/") or any(p in ("", ".", "..") for p in parts):
        refuse("unsafe path " + repr(path))
    return path


def file_lines(data):
    parts = data.split(b"\\n")
    lines = [part + b"\\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def parse(name, data):
    lines = data.split(b"\\n")
    if lines and lines[-1] == b"":
        lines.pop()
    index = 0
    while index < len(lines) and not (
        lines[index].startswith(b"--- ")
        and index + 1 < len(lines)
        and lines[index + 1].startswith(b"+++ ")
    ):
        index += 1
    sections = []
    while index < len(lines):
        if not lines[index].startswith(b"--- ") or index + 1 >= len(lines):
            refuse(name + ": unexpected line " + repr(lines[index][:60]))
        if not lines[index + 1].startswith(b"+++ "):
            refuse(name + ": file header without +++")
        old = header_path(lines[index][4:], "a/")
        new = header_path(lines[index + 1][4:], "b/")
        if new is None:
            refuse(name + ": deletes a file")
        if old is not None and old != new:
            refuse(name + ": renames a file")
        index += 2
        hunks = []
        while index < len(lines) and lines[index].startswith(b"@@"):
            match = HUNK.match(lines[index])
            if match is None:
                refuse(name + ": malformed hunk header")
            old_start = int(match.group(1))
            old_len = int(match.group(2) or 1)
            new_start = int(match.group(3))
            new_len = int(match.group(4) or 1)
            index += 1
            body = []
            seen_old = seen_new = 0
            while seen_old < old_len or seen_new < new_len:
                if index >= len(lines):
                    refuse(name + ": truncated hunk")
                line = lines[index]
                if line[:1] == b" ":
                    seen_old += 1
                    seen_new += 1
                elif line[:1] == b"-":
                    seen_old += 1
                elif line[:1] == b"+":
                    seen_new += 1
                elif line.startswith(b"\\\\ "):
                    pass
                else:
                    refuse(name + ": malformed hunk line " + repr(line[:60]))
                body.append(line)
                index += 1
            while index < len(lines) and lines[index].startswith(b"\\\\ "):
                body.append(lines[index])
                index += 1
            hunks.append((old_start, old_len, new_start, new_len, body))
        if not hunks:
            refuse(name + ": file section without hunks")
        sections.append((old is None, new, hunks))
    if not sections:
        refuse(name + ": no file section")
    return sections


def split_body(body):
    old_lines, new_lines = [], []
    previous = None
    for line in body:
        if line.startswith(b"\\\\ "):
            if previous is None:
                refuse("no-newline marker without a line")
            for target in previous:
                target[-1] = target[-1][:-1]
            continue
        text = line[1:] + b"\\n"
        kind = line[:1]
        previous = []
        if kind in (b" ", b"-"):
            old_lines.append(text)
            previous.append(old_lines)
        if kind in (b" ", b"+"):
            new_lines.append(text)
            previous.append(new_lines)
    return old_lines, new_lines


def apply(name, created, path, hunks):
    if os.path.islink(path):
        refuse(name + ": " + path + " is a symlink")
    if created:
        if os.path.lexists(path):
            refuse(name + ": creates the existing " + path)
        if len(hunks) != 1 or hunks[0][:3] != (0, 0, 1):
            refuse(name + ": a new file is one hunk @@ -0,0 +1,n @@")
        old_lines, new_lines = split_body(hunks[0][4])
        if old_lines:
            refuse(name + ": a new file has no old lines")
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(b"".join(new_lines))
        return
    if not os.path.isfile(path):
        refuse(name + ": " + path + " is not a file of the checkout")
    with open(path, "rb") as handle:
        original = file_lines(handle.read())
    result = []
    cursor = 0
    delta = 0
    for old_start, old_len, new_start, new_len, body in hunks:
        old_lines, new_lines = split_body(body)
        if len(old_lines) != old_len or len(new_lines) != new_len:
            refuse(name + ": hunk line counts disagree with its header")
        start = old_start if old_len == 0 else old_start - 1
        expected_new = old_start + delta
        if old_len == 0:
            expected_new += 1
        elif new_len == 0:
            expected_new -= 1
        if start < cursor or new_start != expected_new:
            refuse(name + ": hunks out of order or offset in " + path)
        if original[start:start + old_len] != old_lines:
            refuse(name + ": hunk at line " + str(old_start) + " of " + path
                   + " does not match exactly (no fuzz, no offset)")
        result.extend(original[cursor:start])
        result.extend(new_lines)
        cursor = start + old_len
        delta += new_len - old_len
    result.extend(original[cursor:])
    with open(path, "wb") as handle:
        handle.write(b"".join(result))


directory = os.environ["CHUTES_PATCH_DIR"]
plan = json.loads(os.environ["CHUTES_PATCH_PLAN"])
for entry in plan:
    name = entry["name"]
    if "/" in name or name in ("", ".", ".."):
        refuse("unsafe patch name " + repr(name))
    with open(os.path.join(directory, name), "rb") as handle:
        data = handle.read()
    if hashlib.sha256(data).hexdigest() != entry["sha256"]:
        refuse(name + " differs from its locked sha256")
    named = set(entry["files"])
    for created, path, hunks in parse(name, data):
        if path not in named:
            refuse(name + " touches " + path + ", outside its named paths")
        apply(name, created, path, hunks)
"""


def amd_sev_checked_recipe(variant: str) -> str:
    """The in-container script of one ``amd-sev-checked`` variant (patches, then deviations)."""

    if variant not in CHECKED_VARIANTS:
        raise ValueError(f"unknown amd-sev-checked variant {variant!r}")
    deviation = (
        ("python3 - <<'PY'\n" + _AMD_SEV_DSC_EDIT + "PY\n") if variant == "gpu" else ""
    )
    flags = " ".join(CHECKED_BUILD_FLAGS)
    return (
        "set -euo pipefail\n"
        f"mkdir -p {AMD_SEV_EDK2_DIR}\n"
        f"cp -a /input/. {AMD_SEV_EDK2_DIR}\n"
        f"cd {AMD_SEV_EDK2_DIR}\n"
        "python3 - <<'PY'\n"
        + _PATCH_APPLIER
        + "PY\n"
        + deviation
        + ": > OvmfPkg/AmdSev/Grub/grub.efi\n"
        + BOOT_RESTRICT_PCD_CHECK
        + "\n"
        "make -C BaseTools -j1\n"
        "export PYTHON_COMMAND=python3\n"
        "set +u; set --; source ./edksetup.sh; set -u\n"
        f"build -p {AMD_SEV_DSC} -a X64 -t GCC -b RELEASE -n 1 {flags} "
        f"-y /output/{CHECKED_BUILD_REPORT} -Y LIBRARY\n"
        "python3 /chutes/platform_guard_vectors.py --cc gcc "
        f"--core {CHECKED_GUARD_CORE} "
        "--vectors /chutes/snp_platform_transcript_vectors_v1.json "
        f"|| exit {GUARD_VECTORS_EXIT}\n"
        f"python3 /chutes/scan-fwcfg-names.py report --edk2 {AMD_SEV_EDK2_DIR} "
        f"--report /output/{CHECKED_BUILD_REPORT} "
        f"--names /chutes/amd-sev-checked-fwcfg-names.json {flags} "
        f"|| exit {FWCFG_SCAN_EXIT}\n"
        "cp Build/AmdSev/RELEASE_GCC/FV/OVMF.fd /output/OVMF.fd\n"
    )


def _contract():
    """The reproduction contract (build locks and records), from guest-tools/scripts."""

    scripts = str(REPO_ROOT / "guest-tools" / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import reproduction_contract  # noqa: E402

    return reproduction_contract


def _sha256_file(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"build input {path} is missing or not a regular file")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _not_qualified(detail: str = "") -> ValueError:
    suffix = f" ({detail})" if detail else ""
    return ValueError(
        f"firmware source/toolchain lock is not qualified; no build started{suffix}"
    )


def _validate_checked_patches(patches: object, patch_root: Path) -> list[str]:
    """The four patches in order; returns the names whose digest is undeclared."""

    expected = [name for name, _files in AMD_SEV_CHECKED_PATCHES]
    if not isinstance(patches, list) or any(
        not isinstance(entry, dict) or set(entry) != {"path", "sha256"}
        for entry in patches
    ):
        raise ValueError(
            "amd-sev-checked firmware lock patches must be [{path, sha256}]"
        )
    paths = [entry["path"] for entry in patches]
    if paths != expected:
        missing = [name for name in expected if name not in paths]
        extra = [path for path in paths if path not in expected]
        raise ValueError(
            "amd-sev-checked firmware lock must list exactly the four patches in "
            f"order (missing {missing}, extra {extra}, or reordered)"
        )
    undeclared = [
        entry["path"] for entry in patches if entry["sha256"] == "not-declared"
    ]
    if not undeclared:
        for entry in patches:
            if not re.fullmatch(r"[0-9a-f]{64}", str(entry["sha256"])):
                raise ValueError(
                    f"patch {entry['path']} needs an exact sha256"
                )
            if _sha256_file(patch_root / entry["path"]) != entry["sha256"]:
                raise ValueError(
                    f"patch {entry['path']} differs from its locked sha256"
                )
    return undeclared


def _validate_checked_submodules(submodules: object) -> None:
    if not isinstance(submodules, list) or not submodules:
        raise ValueError("amd-sev-checked firmware lock submodules must be a list")
    seen = set()
    for entry in submodules:
        if (
            not isinstance(entry, list)
            or len(entry) != 3
            or entry[0] not in (" ", "-")
            or not re.fullmatch(r"[0-9a-f]{40}", str(entry[1]))
            or not isinstance(entry[2], str)
            or not re.fullmatch(r"\S+", entry[2])
            or entry[2] in seen
        ):
            raise ValueError(
                "amd-sev-checked firmware lock submodules must be unique "
                "[state, commit, path] triples with state ' ' or '-'"
            )
        seen.add(entry[2])


def _validate_checked_lock(lock: object, mode: str, patch_root: Path) -> dict:
    if not isinstance(lock, dict):
        raise _not_qualified()
    declared = lock.get("status") == "declared"
    required = AMD_SEV_CHECKED_INPUT_KEYS | {"status", "records"}
    if declared:
        required = required | {"expected_sha256"}
    if (
        set(lock) != required
        or lock["schema"] != LOCK_SCHEMA
        or lock["version"] != 1
        or lock["status"] not in ("not-declared", "declared")
    ):
        raise _not_qualified()
    if lock["recipe"] != AMD_SEV_CHECKED:
        raise ValueError("firmware lock is not an amd-sev-checked recipe lock")
    variant = lock["variant"]
    if variant not in CHECKED_VARIANTS:
        raise ValueError("amd-sev-checked firmware lock variant must be cpu or gpu")
    if lock["dsc"] != AMD_SEV_DSC:
        raise ValueError(f"amd-sev-checked firmware lock must build {AMD_SEV_DSC}")
    if lock["edk2_dir"] != AMD_SEV_EDK2_DIR:
        raise ValueError(
            f"amd-sev-checked firmware lock must build in {AMD_SEV_EDK2_DIR} (module paths "
            "are embedded in the image)"
        )
    if lock["deviations"] != list(CHECKED_VARIANTS[variant]):
        raise ValueError(
            f"amd-sev-checked firmware lock must carry exactly the {variant} variant's "
            "deviations"
        )
    if lock["build_flags"] != list(CHECKED_BUILD_FLAGS):
        raise ValueError(
            "amd-sev-checked firmware lock must carry exactly the recipe's build flags "
            f"{list(CHECKED_BUILD_FLAGS)} (both variants)"
        )
    undeclared = [
        key for key in AMD_SEV_CHECKED_BUILD_STEP_KEYS if lock[key] == "not-declared"
    ]
    if _validate_checked_patches(lock["patches"], patch_root):
        undeclared.append("patches")
    if undeclared:
        raise _not_qualified(", ".join(undeclared) + " not-declared")
    if not re.fullmatch(
        r"[^\s]+@sha256:[0-9a-f]{64}", str(lock["container_image"])
    ) or (not re.fullmatch(r"[0-9a-f]{40}", str(lock["edk2_commit"]))):
        raise ValueError("firmware requires exact container digest and source commit")
    if type(lock["source_date_epoch"]) is not int or lock["source_date_epoch"] < 0:
        raise ValueError("source epoch must be a non-negative integer")
    tools = lock["tool_versions"]
    if (
        not isinstance(tools, dict)
        or set(tools) != set(CHECKED_TOOL_COMMANDS)
        or not all(isinstance(value, str) and value for value in tools.values())
    ):
        raise ValueError(
            "amd-sev-checked firmware lock must record the version of every toolchain "
            f"tool: {sorted(CHECKED_TOOL_COMMANDS)}"
        )
    _validate_checked_submodules(lock["submodules"])
    if mode == "reproduce":
        if not declared:
            raise ValueError(
                "amd-sev-checked firmware lock has no declared digest; run --mode record "
                "on two builders and --mode declare first; no build started"
            )
        if not re.fullmatch(r"[0-9a-f]{64}", str(lock["expected_sha256"])):
            raise ValueError(
                "amd-sev-checked firmware lock needs an exact expected sha256"
            )
        output = _contract().verify_artifact_declaration(
            lock,
            lock["records"],
            artifact="firmware",
            subject={"variant": variant},
        )
        if output != lock["expected_sha256"]:
            raise ValueError(
                "the declared firmware digest differs from its two build records"
            )
    elif declared or lock["records"] != []:
        raise ValueError(
            f"--mode {mode} takes a lock without a declared digest or build records"
        )
    return lock


def validate_lock(
    lock: object,
    recipe: str,
    *,
    mode: str = "reproduce",
    patch_root: Path | None = None,
) -> dict:
    """The declared lock of ``recipe``; anything else refuses before a build starts."""

    if recipe not in RECIPES:
        raise ValueError(f"unknown firmware recipe {recipe!r}")
    if mode not in MODES:
        raise ValueError(f"unknown firmware build mode {mode!r}")
    return _validate_checked_lock(lock, mode, patch_root or FIRMWARE_DIR)


def checked_patch_plan(lock: dict) -> list[dict]:
    """The applier's plan: each locked patch's file name, digest and named edk2 paths."""

    named = dict(AMD_SEV_CHECKED_PATCHES)
    return [
        {
            "name": Path(entry["path"]).name,
            "sha256": entry["sha256"],
            "files": list(named[entry["path"]]),
        }
        for entry in lock["patches"]
    ]


def build_command(
    lock: dict,
    recipe: str,
    source: Path,
    scratch: Path,
    *,
    mounts: tuple | None = None,
) -> list[str]:
    """The offline container command of one recipe (the read-only checkout at /input)."""

    if recipe != AMD_SEV_CHECKED:
        raise ValueError(f"unknown firmware recipe {recipe!r}")
    extra = []
    for target, host in mounts or CHECKED_MOUNTS:
        extra += ["--mount", f"type=bind,src={host},dst={target},readonly"]
    extra += [
        "--env",
        "CHUTES_PATCH_DIR=/chutes/patches",
        "--env",
        "CHUTES_PATCH_PLAN="
        + json.dumps(checked_patch_plan(lock), sort_keys=True, separators=(",", ":")),
    ]
    script = amd_sev_checked_recipe(lock["variant"])
    return [
        "docker",
        "run",
        "--rm",
        "--pull=never",
        "--network=none",
        "--tmpfs",
        "/tmp:exec",  # holds the pinned EDK2_DIR copy
        "--mount",
        f"type=bind,src={source},dst=/input,readonly",
        "--mount",
        f"type=bind,src={scratch},dst=/output",
        *extra,
        "--env",
        f"SOURCE_DATE_EPOCH={lock['source_date_epoch']}",
        "--env",
        "TZ=UTC",
        "--env",
        "LC_ALL=C",
        lock["container_image"],
        "bash",
        "-c",
        script,
    ]


def parse_submodule_status(text: str) -> list[list[str]]:
    """``git submodule status --recursive`` as [state, commit, path] triples (the
    parenthesised ``git describe`` suffix ignored: it depends on the clone's refs)."""

    triples = []
    for line in text.splitlines():
        match = _SUBMODULE_LINE.fullmatch(line)
        if match is None:
            raise ValueError(f"unparseable edk2 submodule status line {line!r}")
        triples.append([match.group(1), match.group(2), match.group(3)])
    return triples


def check_checked_submodules(text: str, locked: list) -> None:
    """The recursive submodule status equals the lock's exact list, line for line."""

    actual = parse_submodule_status(text)
    for state, commit, path in actual:
        if state == "+":
            raise ValueError(f"edk2 submodule {path} is checked out at another commit")
        if state == "U":
            raise ValueError(f"edk2 submodule {path} has merge conflicts")
    if actual != [list(entry) for entry in locked]:
        locked_paths = {entry[2]: entry for entry in locked}
        actual_paths = {entry[2]: entry for entry in actual}
        extra = sorted(set(actual_paths) - set(locked_paths))
        missing = sorted(set(locked_paths) - set(actual_paths))
        changed = sorted(
            path
            for path in set(actual_paths) & set(locked_paths)
            if actual_paths[path] != list(locked_paths[path])
        )
        raise ValueError(
            "edk2 submodule status differs from the lock's exact list "
            f"(extra {extra}, missing {missing}, changed {changed})"
        )


def _check_checkout(source: Path, lock: dict) -> None:
    if (
        subprocess.check_output(
            ["git", "-C", str(source), "rev-parse", "HEAD"], text=True
        ).strip()
        != lock["edk2_commit"]
    ):
        raise ValueError("local edk2 checkout does not match frozen commit")
    if subprocess.check_output(
        ["git", "-C", str(source), "status", "--porcelain", "--untracked-files=all"],
        text=True,
    ).strip():
        raise ValueError("edk2 source must be clean including submodules")
    submodules = subprocess.check_output(
        ["git", "-C", str(source), "submodule", "status", "--recursive"], text=True
    )
    check_checked_submodules(submodules, lock["submodules"])


def _check_tool_versions(lock: dict, commands: dict) -> None:
    # Version stdout is checked inside the same digest-pinned toolchain container.
    for tool, command in commands.items():
        actual = subprocess.check_output(
            [
                "docker",
                "run",
                "--rm",
                "--pull=never",
                "--network=none",
                lock["container_image"],
                *command,
            ],
            text=True,
        ).strip()
        if actual != lock["tool_versions"][tool]:
            raise ValueError(f"{tool} version differs from the build lock")


def _registry(contract, path: Path | None):
    resolved = contract.builder_keys_path(path)
    return contract.load_builder_keys(resolved) if resolved is not None else None


def _main_declare(args: argparse.Namespace, lock: dict) -> int:
    # Declaring reads only the two build records; no checkout or container is touched.
    contract = _contract()
    registry = _registry(contract, args.builder_keys)
    records = [contract.load_document(path) for path in args.record]
    declared = contract.declare_artifact_lock(
        lock,
        records,
        artifact="firmware",
        builder_keys=registry,
        subject={"variant": lock["variant"]},
    )
    if args.output.exists():
        raise ValueError("refusing to overwrite an existing lock")
    contract.atomic_write(
        args.output,
        (json.dumps(declared, sort_keys=True, separators=(",", ":")) + "\n").encode(),
    )
    return 0


def _main_checked(args: argparse.Namespace) -> int:
    """``amd-sev-checked``: record, declare or reproduce one variant."""

    lock = validate_lock(
        json.loads(args.lock.read_bytes()), AMD_SEV_CHECKED, mode=args.mode
    )
    if args.mode == "declare":
        return _main_declare(args, lock)
    contract = _contract()
    if args.mode == "record" and (
        args.signing_key is None or args.builder_public_key is None
    ):
        raise ValueError("--mode record needs --signing-key and --builder-public-key")
    if args.mode == "reproduce":
        registry = _registry(contract, args.builder_keys)
        if registry is not None:
            contract.verify_artifact_declaration(
                lock,
                lock["records"],
                artifact="firmware",
                builder_keys=registry,
                subject={"variant": lock["variant"]},
            )
    if args.source is None:
        raise ValueError("--source (the read-only edk2 checkout) is required")
    for _target, host in CHECKED_MOUNTS:
        if not host.exists() or host.is_symlink():
            raise ValueError(
                f"amd-sev-checked build input {host} is missing; no build started"
            )
    source = args.source.resolve(strict=True)
    _check_checkout(source, lock)
    if args.output.exists():
        raise ValueError("refusing to overwrite an existing output directory")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix="firmware-reproduction-", dir=args.output.parent
    ) as scratch:
        _check_tool_versions(lock, CHECKED_TOOL_COMMANDS)
        build = Path(scratch) / "build"
        build.mkdir()
        try:
            subprocess.run(
                build_command(lock, AMD_SEV_CHECKED, source, build.resolve()),
                check=True,
            )
        except subprocess.CalledProcessError as exc:
            if exc.returncode == GUARD_VECTORS_EXIT:
                raise ValueError(
                    "the patched copy's platform-table guard core disagrees with the transcript "
                    "vectors; no record written"
                ) from exc
            if exc.returncode == FWCFG_SCAN_EXIT:
                raise ValueError(
                    "the edk2 build report names a fw_cfg item outside the committed list "
                    "(firmware/amd-sev-checked-fwcfg-names.json); no record written"
                ) from exc
            if exc.returncode == BOOT_RESTRICT_EXIT:
                raise ValueError(
                    "the patched AmdSevX64.dsc does not set PcdBootRestrictToFirmware|TRUE "
                    "exactly once (FW-2's pin); no build started, no record written"
                ) from exc
            raise
        result = build / "OVMF.fd"
        output_sha256 = hashlib.sha256(result.read_bytes()).hexdigest()
        if args.mode == "reproduce" and output_sha256 != lock["expected_sha256"]:
            raise ValueError("rebuilt firmware differs; it is not reproduced")
        publish = Path(scratch) / "publish"
        publish.mkdir()
        result.replace(publish / CHECKED_FIRMWARE_FILENAMES[lock["variant"]])
        (build / CHECKED_BUILD_REPORT).replace(publish / CHECKED_BUILD_REPORT)
        if args.mode == "record":
            record = contract.sign_artifact_record(
                {
                    "artifact": "firmware",
                    "variant": lock["variant"],
                    "inputs_sha256": contract.artifact_inputs_sha256(lock),
                    "output_sha256": output_sha256,
                },
                signing_key=args.signing_key,
                builder_public_key=args.builder_public_key,
            )
            (publish / CHECKED_RECORD_NAME).write_bytes(
                contract.canonical_bytes(record)
            )
        os.replace(publish, args.output)
        shutil.rmtree(build, ignore_errors=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lock", type=Path, required=True)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--recipe", choices=RECIPES, default=AMD_SEV_CHECKED)
    parser.add_argument("--mode", choices=MODES, default="reproduce")
    parser.add_argument(
        "--signing-key", type=Path, help="record: this builder's cosign key"
    )
    parser.add_argument(
        "--builder-public-key", type=Path, help="record: this builder's registered key"
    )
    parser.add_argument(
        "--builder-keys",
        type=Path,
        help="declare/reproduce: chutes.release-builder-keys.v1 (or "
        "CHUTES_RELEASE_BUILDER_KEYS)",
    )
    parser.add_argument(
        "--record",
        type=Path,
        action="append",
        default=[],
        help="declare: a build record",
    )
    return _main_checked(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
