#!/usr/bin/env python3
"""Rebuild the guest kernel's bzImage reproducibly from a kernel build lock.

The kernel patches touch built-in code only and add no exported symbol, header or structure, so
the recipe rebuilds only the bzImage of each pinned Ubuntu line and keeps Canonical's packages for
everything else. The lock is a ``chutes.kernel-build-lock.v1`` document. Two lines:

- ``7.0.0-30-generic``: ``linux`` ``7.0.0-30.30`` (the 26.04 CPU family), lock
  ``guest-tools/build-inputs/kernel-7.0.0-30.30.json``, container
  ``guest-tools/kernel/Dockerfile.kernel-7.0.0-30``;
- ``7.0.0-28-generic``: ``linux-hwe-7.0`` ``7.0.0-28.28~24.04.1`` (the GPU family), lock
  ``guest-tools/build-inputs/kernel-hwe-7.0.0-28.28.json``, container
  ``guest-tools/kernel/Dockerfile.kernel-hwe-7.0.0-28``.

Modes (every container runs ``--pull=never --network=none`` as the calling user):

- ``--mode inputs``: inside the line's container, unpack the official ``linux-modules-*`` and
  ``linux-image-*`` debs, take ``/boot/config-<release>`` and ``System.map-<release>``,
  decompress the official ``vmlinuz`` with the source tree's ``scripts/extract-vmlinux`` and read
  the module certificate (the ``module_cert_size`` bytes at ``system_certificate_list``) with the
  same standard-library ELF/``System.map`` reader as the post-build check; write the DER, its
  sha256 and the certificate-only PEM -- the values the lock's ``config_sha256``,
  ``signing_cert_sha256`` and the ``CONFIG_MODULE_SIG_KEY`` make override take. Nothing is
  written outside ``--output``.
- ``--mode record`` (no ``expected_sha256``) and ``--mode reproduce`` (the declared digest
  enforced): unpack the digest-checked source package into the fixed build path, apply the
  locked patches with the exact-context applier, check every toolchain identity the official
  config records (``tool_versions``, by the kernel's own version scripts) before
  ``olddefconfig``, require ``olddefconfig`` to leave the official config byte-identical apart
  from the one deviation ``CONFIG_MODULE_ALLOW_BTF_MISMATCH=y``, run ``make bzImage``
  with exactly three command-line overrides -- ``CONFIG_MODULE_SIG_KEY=<the fixed certificate
  path>``, ``JOBS=1`` and ``KERNELRELEASE=<the line's release>`` -- besides ``CC=``, ``RUSTC=``
  and ``BINDGEN=`` from ``tool_versions`` (no ``CONFIG_DEBUG_SECTION_MISMATCH``, no ``HOSTCC``,
  no ``HOSTRUSTC``), with the fixed ``KBUILD_*`` values and ``SOURCE_DATE_EPOCH`` in the
  environment; then, before any record or output, the post-build check: the build tree's
  ``include/config/kernel.release`` and the image's setup-header ``kernel_version`` string and
  ``linux_banner`` name the line's release, no ``certs/signing_key.pem`` exists (kbuild never
  generated a key) and ``certs/signing_key.x509`` and the built ``vmlinux``'s module-certificate
  span hash to ``signing_cert_sha256``. ``record`` writes the bzImage and a build record signed
  with the builder's own cosign key over the lock's inputs digest.
- ``--mode declare``: the declared lock from two equal records of two distinct keys of the
  ``chutes.release-builder-keys.v1`` registry.

A lock whose build-step inputs are ``not-declared`` (the container image, the config and
certificate digests, the tool versions, the patches) refuses before any container.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.util
import io
import json
import mmap
import os
import re
import shlex
import shutil
import struct
import subprocess  # nosec B404 - fixed argv; the container and the version probes.
import sys
import tarfile
import tempfile
from pathlib import Path

LOCK_SCHEMA = "chutes.kernel-build-lock.v1"
MODES = ("inputs", "record", "declare", "reproduce")
NOT_DECLARED = "not-declared"
KERNEL_DIR = Path(__file__).resolve().parent
REPO_ROOT = KERNEL_DIR.parents[1]

# The two pinned lines (the lock's ``line`` is the official release).
LINES = {
    "7.0.0-30-generic": {
        "lock": "kernel-7.0.0-30.30.json",
        "package": "linux",
        "version": "7.0.0-30.30",
        # the build container's snapshot (Dockerfile.kernel-7.0.0-30: the first after its base image)
        "snapshot": "20260913T000000Z",
        "dockerfile": "Dockerfile.kernel-7.0.0-30",
        "patch_dir": "patches/7.0.0-30.30",
        "source_files": ("linux_7.0.0-30.30.diff.gz", "linux_7.0.0.orig.tar.gz"),
        "dsc": "linux_7.0.0-30.30.dsc",
        # Ubuntu's kmake: CC=$(CROSS_COMPILE)$(gcc), RUSTC=$(rustc), BINDGEN=$(bindgen)
        # (debian/rules.d/0-common-vars.mk:91-94, :192-204 of the source package).
        "drivers": {
            "gcc": "x86_64-linux-gnu-gcc",
            "rustc": "rustc",
            "bindgen": "bindgen",
        },
        # KBUILD_BUILD_VERSION = Ubuntu's uploadnum (0-common-vars.mk:65-70).
        "kbuild_version": "30-Ubuntu",
    },
    "7.0.0-28-generic": {
        "lock": "kernel-hwe-7.0.0-28.28.json",
        "package": "linux-hwe-7.0",
        "version": "7.0.0-28.28~24.04.1",
        "snapshot": "20260723T000000Z",
        "dockerfile": "Dockerfile.kernel-hwe-7.0.0-28",
        "patch_dir": "patches/7.0.0-28.28-hwe",
        "source_files": (
            "linux-hwe-7.0_7.0.0-28.28~24.04.1.diff.gz",
            "linux-hwe-7.0_7.0.0.orig.tar.gz",
        ),
        "dsc": "linux-hwe-7.0_7.0.0-28.28~24.04.1.dsc",
        # The HWE tree names gcc-13, rustc-1.91 and bindgen-0.65
        # (debian.hwe-7.0/rules.d/hooks.mk:5-8).
        "drivers": {
            "gcc": "x86_64-linux-gnu-gcc-13",
            "rustc": "rustc-1.91",
            "bindgen": "bindgen-0.65",
        },
        "kbuild_version": "28~24.04.1-Ubuntu",
    },
}

# The one config deviation: the kernel rejects a module whose split BTF does not match vmlinux
# unless this is set, and both official configs carry CONFIG_DEBUG_INFO_BTF_MODULES=y with it
# unset.
CONFIG_DEVIATION = "CONFIG_MODULE_ALLOW_BTF_MISMATCH=y"
CONFIG_DEVIATION_UNSET = "# CONFIG_MODULE_ALLOW_BTF_MISMATCH is not set"
CONFIG_DEVIATIONS = (CONFIG_DEVIATION,)

# tool_versions: each tool and the official-config symbols its identity must reproduce (Kconfig
# recomputes them from the toolchain, linux@v7.0 init/Kconfig, Makefile:726-728).
TOOL_SYMBOLS = {
    "gcc": ("CONFIG_CC_VERSION_TEXT", "CONFIG_GCC_VERSION"),
    "binutils": ("CONFIG_AS_VERSION", "CONFIG_LD_VERSION"),
    "pahole": ("CONFIG_PAHOLE_VERSION",),
    "rustc": ("CONFIG_RUSTC_VERSION_TEXT",),
    "bindgen": ("CONFIG_BINDGEN_VERSION_TEXT",),
}
# The tools whose driver the make invocation names (CC=, RUSTC=, BINDGEN=).
DRIVER_VARIABLES = {"gcc": "CC", "rustc": "RUSTC", "bindgen": "BINDGEN"}

# Container paths (fixed: the source tree is copied into one build path).
BUILD_ROOT = "/build"
BUILD_TREE = "/build/linux"
SOURCE_MOUNT = "/input"
INPUTS_MOUNT = "/chutes/inputs"
RECIPE_MOUNT = "/chutes/recipe"
LOCK_MOUNT = "/chutes/lock.json"
PATCH_MOUNT = "/chutes/patches"
DEBS_MOUNT = "/debs"
OUTPUT_MOUNT = "/output"
# The certificate-only PEM of the official module certificate (--mode inputs writes it), outside
# the source tree: with the official certs/signing_key.pem kbuild would generate a fresh random
# key (certs/Makefile gen_key); with this value extract-cert embeds the official certificate.
MODULE_CERT_PEM = f"{INPUTS_MOUNT}/module-cert.pem"
MAKE_OVERRIDE_NAMES = ("CONFIG_MODULE_SIG_KEY", "JOBS", "KERNELRELEASE")
ALLOWED_MAKE_VARIABLES = frozenset({*DRIVER_VARIABLES.values(), *MAKE_OVERRIDE_NAMES})

# --mode inputs outputs (also the record/reproduce --inputs directory).
INPUT_CONFIG = "config"
INPUT_SYSTEM_MAP = "System.map"
CERT_DER = "module-cert.der"
CERT_SHA256 = "module-cert.der.sha256"
CERT_PEM = "module-cert.pem"
INPUTS_RECORD = "kernel-inputs.json"
INPUTS_RECORD_SCHEMA = "chutes.kernel-build-inputs.v1"
RECORD_NAME = "kernel-build-record.json"

# In-container check exits (refused by name on the host; no record written).
TOOL_CHECK_EXIT = 44
CONFIG_CHECK_EXIT = 45
INPUTS_CHECK_EXIT = 46
REFUSAL_FILE = "refusal.txt"

# The lock's build-step inputs, ``not-declared`` until they are filled, before any record is
# signed.
BUILD_STEP_KEYS = (
    "config_sha256",
    "signing_cert_sha256",
    "patches",
    "container_image",
    "tool_versions",
)
LOCK_INPUT_KEYS = frozenset(
    {
        "schema",
        "version",
        "line",
        "source",
        "config_sha256",
        "config_deviations",
        "signing_cert_sha256",
        "patches",
        "container_image",
        "source_date_epoch",
        "kbuild",
        "tool_versions",
    }
)
KBUILD_KEYS = frozenset({"user", "host", "timestamp", "version", "make_overrides"})
# The kernel patches in application order, each with the kernel paths it may touch. Both lines
# carry the same set byte for byte (guest-tools/kernel/patches/<line dir>/, described in the
# README.md there).
_PATCH_SET = {
    "0001-k-a-tdx-user-cpuid-answers-zeros.patch": ("arch/x86/coco/tdx/tdx.c",),
    "0002-k-b-snp-user-vmmcall-answers-eperm.patch": ("arch/x86/coco/sev/vc-handle.c",),
    "0003-k-c-snp-user-cpuid-from-an-online-time-cache.patch": (
        "arch/x86/coco/sev/vc-handle.c",
        "arch/x86/coco/sev/vc-shared.c",
    ),
    "0004-k-d-kvmclock-off-under-a-trusted-tsc.patch": ("arch/x86/kernel/kvmclock.c",),
    "0005-k-e-snp-user-rdtsc-intercept-refused.patch": (
        "arch/x86/coco/sev/vc-shared.c",
    ),
    "0006-k-g-kvm-no-shared-per-cpu-pages-in-a-confidential-guest.patch": (
        "arch/x86/kernel/kvm.c",
    ),
    "0007-k-h-aml-system-memory-never-maps-usable-ram.patch": (
        "drivers/acpi/acpica/exregion.c",
    ),
    "0008-k-i-a-confidential-guest-adopts-kvm-or-no-hypervisor-identity.patch": (
        "arch/x86/kernel/cpu/hypervisor.c",
    ),
    "0009-k-j-no-forced-hpet-or-host-chosen-rcba.patch": (
        "arch/x86/kernel/hpet.c",
        "arch/x86/kernel/quirks.c",
        "drivers/pci/quirks.c",
    ),
}
KERNEL_PATCHES: dict[str, dict[str, tuple[str, ...]]] = {
    line: dict(_PATCH_SET) for line in LINES
}

HEX64 = re.compile(r"[0-9a-f]{64}")
IMAGE_DIGEST = re.compile(r"[^\s@]+@sha256:[0-9a-f]{64}")


def _not_qualified(detail: str = "") -> ValueError:
    suffix = f" ({detail})" if detail else ""
    return ValueError(f"kernel build lock is not qualified; no build started{suffix}")


def _sha256_file(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"build input {path} is missing or not a regular file")
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _contract():
    """The reproduction contract (build locks and records), from guest-tools/scripts."""

    scripts = str(REPO_ROOT / "guest-tools" / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import reproduction_contract  # noqa: E402

    return reproduction_contract


# --- the lock -----------------------------------------------------------------------------------


def expected_make_overrides(line: str) -> list[str]:
    """The three make command-line overrides of ``line`` (modelled on Ubuntu's kmake)."""

    return [
        f"CONFIG_MODULE_SIG_KEY={MODULE_CERT_PEM}",
        "JOBS=1",
        f"KERNELRELEASE={line}",
    ]


def _validate_make_overrides(overrides: object, line: str) -> list[str]:
    if not isinstance(overrides, list) or not all(
        isinstance(item, str) for item in overrides
    ):
        raise ValueError("kernel lock kbuild.make_overrides must be a list of strings")
    names = []
    for item in overrides:
        name, separator, value = item.partition("=")
        if not separator or not name:
            raise ValueError(f"kernel make override {item!r} is not NAME=VALUE")
        if name not in MAKE_OVERRIDE_NAMES:
            raise ValueError(
                f"kernel make override {name} is not one of the three command-line "
                f"overrides {list(MAKE_OVERRIDE_NAMES)}"
            )
        if name == "CONFIG_MODULE_SIG_KEY" and value != MODULE_CERT_PEM:
            raise ValueError(
                "CONFIG_MODULE_SIG_KEY must be the recipe's fixed certificate path "
                f"{MODULE_CERT_PEM} (certs/signing_key.pem makes kbuild generate a key; an "
                "empty value signs nothing)"
            )
        if name == "KERNELRELEASE" and value != line:
            raise ValueError(
                f"KERNELRELEASE must be the line's official release {line}, got {value!r}"
            )
        if name == "JOBS" and value != "1":
            raise ValueError(
                "JOBS must be 1 (pahole's BTF encoding follows the job count)"
            )
        names.append(name)
    if overrides != expected_make_overrides(line):
        raise ValueError(
            "kernel lock kbuild.make_overrides must be exactly "
            f"{expected_make_overrides(line)}"
        )
    return overrides


def _validate_tool_versions(tools: object, line: str) -> dict:
    if not isinstance(tools, dict):
        raise ValueError("kernel lock tool_versions must be an object")
    missing = [tool for tool in TOOL_SYMBOLS if tool not in tools]
    if missing:
        raise ValueError(
            f"kernel lock tool_versions lacks {', '.join(missing)} (gcc, binutils, pahole, "
            "rustc and bindgen are each recorded)"
        )
    extra = sorted(set(tools) - set(TOOL_SYMBOLS))
    if extra:
        raise ValueError(f"kernel lock tool_versions names unknown tools {extra}")
    drivers = LINES[line]["drivers"]
    for tool, symbols in TOOL_SYMBOLS.items():
        entry = tools[tool]
        expected = set(symbols) | ({"driver"} if tool in DRIVER_VARIABLES else set())
        if not isinstance(entry, dict) or set(entry) != expected:
            raise ValueError(
                f"kernel lock tool_versions.{tool} must be exactly {sorted(expected)}"
            )
        for symbol in symbols:
            value = entry[symbol]
            if not isinstance(value, str) or not value or value != value.strip():
                raise ValueError(
                    f"kernel lock tool_versions.{tool}.{symbol} must be the official "
                    "config's exact value"
                )
        if tool in DRIVER_VARIABLES and entry["driver"] != drivers[tool]:
            raise ValueError(
                f"kernel lock tool_versions.{tool}.driver must be {drivers[tool]} for "
                f"{line}"
            )
    if not tools["gcc"]["CONFIG_CC_VERSION_TEXT"].startswith(
        tools["gcc"]["driver"] + " "
    ):
        raise ValueError(
            "CONFIG_CC_VERSION_TEXT names the compiler driver whose --version reproduces "
            "it: tool_versions.gcc.driver must be that driver"
        )
    return tools


def _validate_patches(patches: object, line: str) -> list[dict]:
    """The line's exact patch set, in order, each file at its locked digest."""

    if not isinstance(patches, list) or not patches:
        raise ValueError("kernel lock patches must be a non-empty list")
    prefix = LINES[line]["patch_dir"] + "/"
    for entry in patches:
        if not isinstance(entry, dict) or set(entry) != {"path", "sha256"}:
            raise ValueError("kernel lock patches are {path, sha256}")
        if not isinstance(entry["path"], str) or not entry["path"].startswith(prefix):
            raise ValueError(f"kernel patch {entry['path']!r} is not under {prefix}")
        if not isinstance(entry["sha256"], str) or not HEX64.fullmatch(entry["sha256"]):
            raise ValueError(f"kernel patch {entry['path']} needs a sha256")
    expected = [prefix + name for name in sorted(KERNEL_PATCHES[line])]
    if [entry["path"] for entry in patches] != expected:
        raise ValueError(
            f"kernel lock patches must be exactly the line's set, in order: {expected}"
        )
    for entry in patches:
        if _sha256_file(KERNEL_DIR / entry["path"]) != entry["sha256"]:
            raise ValueError(
                f"kernel patch {entry['path']} differs from its locked sha256"
            )
    return patches


def _validate_source(source: object, line: str) -> dict:
    facts = LINES[line]
    if not isinstance(source, dict) or set(source) != {"dsc_sha256", "files"}:
        raise ValueError("kernel lock source is {dsc_sha256, files}")
    if not isinstance(source["dsc_sha256"], str) or not HEX64.fullmatch(
        source["dsc_sha256"]
    ):
        raise ValueError("kernel lock source.dsc_sha256 must be a sha256")
    files = source["files"]
    if (
        not isinstance(files, list)
        or [entry.get("name") if isinstance(entry, dict) else None for entry in files]
        != sorted(facts["source_files"])
        or any(
            set(entry) != {"name", "sha256"}
            or not isinstance(entry["sha256"], str)
            or not HEX64.fullmatch(entry["sha256"])
            for entry in files
        )
    ):
        raise ValueError(
            f"kernel lock source.files must name exactly {sorted(facts['source_files'])} "
            "with their sha256"
        )
    return source


def validate_lock(lock: object, mode: str = "reproduce") -> dict:
    """The kernel lock for ``mode``; anything else refuses before any container starts."""

    if mode not in MODES:
        raise ValueError(f"unknown kernel build mode {mode!r}")
    if not isinstance(lock, dict):
        raise _not_qualified()
    declared = lock.get("status") == "declared"
    required = LOCK_INPUT_KEYS | {"status", "records"}
    if declared:
        required = required | {"expected_sha256"}
    if (
        set(lock) != required
        or lock["schema"] != LOCK_SCHEMA
        or lock["version"] != 1
        or lock["status"] not in (NOT_DECLARED, "declared")
    ):
        raise _not_qualified()
    line = lock["line"]
    if line not in LINES:
        raise ValueError(f"kernel lock line must be one of {sorted(LINES)}")
    _validate_source(lock["source"], line)
    if lock["config_deviations"] != list(CONFIG_DEVIATIONS):
        raise ValueError(
            f"kernel lock config_deviations must be exactly {list(CONFIG_DEVIATIONS)}"
        )
    if type(lock["source_date_epoch"]) is not int or lock["source_date_epoch"] < 0:
        raise ValueError("kernel lock source_date_epoch must be a non-negative integer")
    kbuild = lock["kbuild"]
    if not isinstance(kbuild, dict) or set(kbuild) != KBUILD_KEYS:
        raise ValueError(f"kernel lock kbuild must be exactly {sorted(KBUILD_KEYS)}")
    for key in ("user", "host", "timestamp"):
        if not isinstance(kbuild[key], str) or not kbuild[key].strip():
            raise ValueError(f"kernel lock kbuild.{key} must be a fixed value")
    if kbuild["version"] != LINES[line]["kbuild_version"]:
        raise ValueError(
            f"kernel lock kbuild.version must be {LINES[line]['kbuild_version']} (the "
            "line's KBUILD_BUILD_VERSION)"
        )
    _validate_make_overrides(kbuild["make_overrides"], line)
    undeclared = [key for key in BUILD_STEP_KEYS if lock[key] == NOT_DECLARED]
    for key in ("config_sha256", "signing_cert_sha256"):
        if key not in undeclared and (
            not isinstance(lock[key], str) or not HEX64.fullmatch(lock[key])
        ):
            raise ValueError(f"kernel lock {key} must be a sha256")
    if "container_image" not in undeclared and not IMAGE_DIGEST.fullmatch(
        str(lock["container_image"])
    ):
        raise ValueError("kernel lock container_image must be an exact image digest")
    if "tool_versions" not in undeclared:
        _validate_tool_versions(lock["tool_versions"], line)
    if "patches" not in undeclared:
        _validate_patches(lock["patches"], line)
    if mode == "inputs":
        # The input step runs in the line's container and produces the config and
        # certificate digests: it needs only the container.
        if "container_image" in undeclared:
            raise _not_qualified("container_image not-declared")
    elif undeclared:
        raise _not_qualified(", ".join(undeclared) + " not-declared")
    if mode == "reproduce":
        if not declared:
            raise ValueError(
                "kernel lock has no declared digest; run --mode record on two builders and "
                "--mode declare first; no build started"
            )
        if not isinstance(lock["expected_sha256"], str) or not HEX64.fullmatch(
            lock["expected_sha256"]
        ):
            raise ValueError("kernel lock needs an exact expected sha256")
        output = _contract().verify_artifact_declaration(
            lock, lock["records"], artifact="kernel", subject={"line": line}
        )
        if output != lock["expected_sha256"]:
            raise ValueError(
                "the declared kernel digest differs from its two build records"
            )
    elif mode in ("record", "declare") and (declared or lock["records"] != []):
        raise ValueError(
            f"--mode {mode} takes a lock without a declared digest or build records"
        )
    return lock


# --- the official config and the toolchain identities ---------------------------------------------


_CONFIG_LINE = re.compile(r"(CONFIG_[A-Za-z0-9_]+)=(.*)")


def config_values(text: str) -> dict[str, str]:
    """``CONFIG_*`` symbol -> its value as the config states it (strings unquoted)."""

    values = {}
    for line in text.splitlines():
        match = _CONFIG_LINE.fullmatch(line)
        if match is None:
            continue
        value = match.group(2)
        if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
            value = value[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        values[match.group(1)] = value
    return values


def check_tool_versions_against_config(lock: dict, config_text: str) -> None:
    """The lock's ``tool_versions`` equal the official config's records, symbol by symbol."""

    values = config_values(config_text)
    for tool, symbols in TOOL_SYMBOLS.items():
        for symbol in symbols:
            if symbol not in values:
                raise ValueError(f"the official config records no {symbol}")
            if lock["tool_versions"][tool][symbol] != values[symbol]:
                raise ValueError(
                    f"kernel lock tool_versions.{tool}.{symbol} differs from the official "
                    f"config's record ({values[symbol]!r})"
                )


def expected_config(official: str) -> str:
    """The official config with the one deviation applied (exactly once)."""

    lines = official.split("\n")
    if lines.count(CONFIG_DEVIATION_UNSET) != 1 or CONFIG_DEVIATION in lines:
        raise ValueError(
            "the official config must leave CONFIG_MODULE_ALLOW_BTF_MISMATCH unset exactly "
            "once (the one locked deviation)"
        )
    return "\n".join(
        CONFIG_DEVIATION if line == CONFIG_DEVIATION_UNSET else line for line in lines
    )


def check_config(expected: str, actual: str) -> None:
    """``olddefconfig`` must leave the expected config byte-identical."""

    if actual == expected:
        return
    wanted = expected.splitlines()
    produced = actual.splitlines()
    removed = [line for line in wanted if line not in produced][:5]
    added = [line for line in produced if line not in wanted][:5]
    raise ValueError(
        "olddefconfig changed the official config beyond the one locked deviation "
        f"(lost {removed}, gained {added})"
    )


def make_variables(lock: dict) -> list[str]:
    """The make variables of ``make bzImage``: CC/RUSTC/BINDGEN and the three overrides."""

    tools = lock["tool_versions"]
    variables = [
        f"{DRIVER_VARIABLES[tool]}={tools[tool]['driver']}" for tool in DRIVER_VARIABLES
    ]
    variables += list(lock["kbuild"]["make_overrides"])
    check_make_variables(variables, lock)
    return variables


def check_make_variables(variables: list[str], lock: dict) -> None:
    """Exactly CC=, RUSTC=, BINDGEN= (the drivers ``tool_versions`` names) and the three
    overrides; any other make variable (``CONFIG_DEBUG_SECTION_MISMATCH``, ``LOCALVERSION``,
    ``HOSTCC``, ``HOSTRUSTC``, ...) refuses."""

    names = []
    for item in variables:
        name, separator, _value = item.partition("=")
        if not separator:
            raise ValueError(f"make argument {item!r} is not a variable assignment")
        if name not in ALLOWED_MAKE_VARIABLES:
            raise ValueError(
                f"make variable {name} is outside the recipe's closed set "
                f"{sorted(ALLOWED_MAKE_VARIABLES)}"
            )
        names.append(name)
    if len(names) != len(set(names)) or set(names) != ALLOWED_MAKE_VARIABLES:
        raise ValueError(
            f"make variables must be exactly {sorted(ALLOWED_MAKE_VARIABLES)} once each"
        )
    tools = lock["tool_versions"]
    for tool, variable in DRIVER_VARIABLES.items():
        if f"{variable}={tools[tool]['driver']}" not in variables:
            raise ValueError(
                f"{variable} must be the driver tool_versions names for {tool}"
            )
    _validate_make_overrides(
        [item for item in variables if item.split("=", 1)[0] in MAKE_OVERRIDE_NAMES],
        lock["line"],
    )


def kbuild_environment(lock: dict) -> dict[str, str]:
    """The fixed build environment (recorded in the lock's ``kbuild``)."""

    kbuild = lock["kbuild"]
    return {
        "KBUILD_BUILD_TIMESTAMP": kbuild["timestamp"],
        "KBUILD_BUILD_USER": kbuild["user"],
        "KBUILD_BUILD_HOST": kbuild["host"],
        "KBUILD_BUILD_VERSION": kbuild["version"],
        "SOURCE_DATE_EPOCH": str(lock["source_date_epoch"]),
        "TZ": "UTC",
        "LC_ALL": "C",
    }


def probe_tool_versions(lock: dict, srctree: Path, run=subprocess.run) -> dict:
    """What Kconfig would record for this container's toolchain, computed by the kernel's own
    version scripts with the drivers ``tool_versions`` names (inside the build container,
    before ``olddefconfig``)."""

    tools = lock["tool_versions"]
    cc = tools["gcc"]["driver"]

    def output(argv: list[str], *, env: dict | None = None) -> str:
        result = run(
            argv,
            capture_output=True,
            text=True,
            check=False,
            cwd=str(srctree),
            env=env,
        )
        return result.stdout

    def second_word(text: str) -> str:
        words = text.split()
        return words[1] if len(words) >= 2 else ""

    c_locale = dict(os.environ, LC_ALL="C")
    scripts = srctree / "scripts"
    lines = output([cc, "--version"], env=c_locale).splitlines()
    return {
        "CONFIG_CC_VERSION_TEXT": (lines[0] if lines else "").replace("#", ""),
        "CONFIG_GCC_VERSION": second_word(
            output(["sh", str(scripts / "cc-version.sh"), cc])
        ),
        "CONFIG_AS_VERSION": second_word(
            output(["sh", str(scripts / "as-version.sh"), cc])
        ),
        "CONFIG_LD_VERSION": second_word(
            output(["sh", str(scripts / "ld-version.sh"), "ld"])
        ),
        "CONFIG_PAHOLE_VERSION": output(
            ["sh", str(scripts / "pahole-version.sh"), "pahole"]
        ).strip(),
        "CONFIG_RUSTC_VERSION_TEXT": output([tools["rustc"]["driver"], "--version"])
        .strip()
        .replace("#", ""),
        "CONFIG_BINDGEN_VERSION_TEXT": output(
            [tools["bindgen"]["driver"], "--version", "workaround-for-0.69.0"]
        ).strip(),
    }


def check_probed_versions(lock: dict, probed: dict) -> None:
    """Each probed identity equals the lock's (= the official config's) record, by name."""

    for tool, symbols in TOOL_SYMBOLS.items():
        for symbol in symbols:
            expected = lock["tool_versions"][tool][symbol]
            if probed.get(symbol) != expected:
                raise ValueError(
                    f"the container's {tool} reports {symbol}={probed.get(symbol)!r}, not "
                    f"the official config's {expected!r}; no olddefconfig, no build"
                )


# --- the standard-library ELF / System.map reader (inputs and the post-build check) -----------------


def system_map_symbols(text: str, names: tuple[str, ...]) -> dict[str, int]:
    """The addresses of ``names`` in a ``System.map`` (each exactly once)."""

    found: dict[str, list[int]] = {name: [] for name in names}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[2] in found:
            found[parts[2]].append(int(parts[0], 16))
    result = {}
    for name in names:
        if len(found[name]) != 1:
            raise ValueError(
                f"System.map names {name} {len(found[name])} times (exactly once needed)"
            )
        result[name] = found[name][0]
    return result


def elf_sections(data: bytes) -> list[tuple[int, int, int]]:
    """``(address, file offset, size)`` of every allocated, file-backed ELF64 section."""

    if data[:4] != b"\x7fELF" or data[4] != 2 or data[5] != 1:
        raise ValueError("not a little-endian ELF64 image")
    shoff = struct.unpack_from("<Q", data, 0x28)[0]
    shentsize, shnum = struct.unpack_from("<HH", data, 0x3A)
    if shoff == 0 or shentsize < 0x40 or shoff + shnum * shentsize > len(data):
        raise ValueError("the ELF image carries no readable section header table")
    sections = []
    for index in range(shnum):
        base = shoff + index * shentsize
        sh_type, sh_flags, sh_addr, sh_offset, sh_size = struct.unpack_from(
            "<IQQQQ", data, base + 4
        )
        # SHF_ALLOC and not SHT_NOBITS (8).
        if sh_flags & 0x2 and sh_type != 8 and sh_size:
            sections.append((sh_addr, sh_offset, sh_size))
    return sections


def read_virtual(data: bytes, address: int, size: int) -> bytes:
    """``size`` bytes at the link-time ``address`` of an ELF64 image."""

    for start, offset, length in elf_sections(data):
        if start <= address and address + size <= start + length:
            begin = offset + (address - start)
            if begin + size > len(data):
                break
            return data[begin : begin + size]
    raise ValueError(f"no ELF section holds {size} bytes at {address:#x}")


def module_certificate(vmlinux: bytes, system_map: str) -> bytes:
    """The module certificate: the ``module_cert_size`` bytes at ``system_certificate_list``
    (certs/system_certificates.S)."""

    symbols = system_map_symbols(
        system_map, ("system_certificate_list", "module_cert_size")
    )
    (size,) = struct.unpack("<Q", read_virtual(vmlinux, symbols["module_cert_size"], 8))
    if not 0 < size < 1 << 20:
        raise ValueError(f"module_cert_size {size} is not a certificate size")
    der = read_virtual(vmlinux, symbols["system_certificate_list"], size)
    if der[:1] != b"\x30":
        raise ValueError("the module certificate span is not a DER SEQUENCE")
    return der


def certificate_pem(der: bytes) -> str:
    """The certificate-only PEM of ``der``."""

    body = base64.b64encode(der).decode("ascii")
    lines = [body[index : index + 64] for index in range(0, len(body), 64)]
    return (
        "-----BEGIN CERTIFICATE-----\n"
        + "\n".join(lines)
        + "\n-----END CERTIFICATE-----\n"
    )


def c_string(data: bytes, offset: int, limit: int = 512) -> str:
    end = data.find(b"\0", offset, offset + limit)
    if end < 0:
        raise ValueError("unterminated version string")
    return data[offset:end].decode("ascii", "replace")


def setup_header_version(bzimage: bytes) -> str:
    """The setup header's ``kernel_version`` string (arch/x86/boot/header.S, version.c)."""

    if len(bzimage) < 0x210 or bzimage[0x202:0x206] != b"HdrS":
        raise ValueError("the image carries no x86 boot setup header")
    (pointer,) = struct.unpack_from("<H", bzimage, 0x20E)
    if not pointer:
        raise ValueError("the image's setup header names no kernel_version string")
    return c_string(bzimage, pointer + 0x200)


def linux_banner(vmlinux: bytes, system_map: str) -> str:
    """``linux_banner`` (init/version-timestamp.c) of an ELF64 vmlinux."""

    address = system_map_symbols(system_map, ("linux_banner",))["linux_banner"]
    for start, offset, length in elf_sections(vmlinux):
        if start <= address < start + length:
            begin = offset + (address - start)
            return c_string(vmlinux, begin, min(512, start + length - address))
    raise ValueError(f"no ELF section holds linux_banner at {address:#x}")


def post_build_check(tree: Path, lock: dict) -> bytes:
    """Refuse by name before any record or output; returns the bzImage."""

    line = lock["line"]
    release = (tree / "include/config/kernel.release").read_text(encoding="ascii")
    if release != line + "\n":
        raise ValueError(
            f"include/config/kernel.release is {release.strip()!r}, not the line's release "
            f"{line}; no record written"
        )
    bzimage = (tree / "arch/x86/boot/bzImage").read_bytes()
    if not setup_header_version(bzimage).startswith(line + " "):
        raise ValueError(
            f"the image's setup-header kernel_version does not name {line}; no record "
            "written"
        )
    system_map = (tree / "System.map").read_text(encoding="ascii")
    with (tree / "vmlinux").open("rb") as handle, mmap.mmap(
        handle.fileno(), 0, access=mmap.ACCESS_READ
    ) as vmlinux:
        banner = linux_banner(vmlinux, system_map)
        span = module_certificate(vmlinux, system_map)
    if not banner.startswith(f"Linux version {line} "):
        raise ValueError(f"linux_banner does not name {line}; no record written")
    if (tree / "certs/signing_key.pem").exists():
        raise ValueError(
            "the build tree holds certs/signing_key.pem: kbuild generated a module key; no "
            "record written"
        )
    certificate = tree / "certs/signing_key.x509"
    if _sha256_file(certificate) != lock["signing_cert_sha256"]:
        raise ValueError(
            "certs/signing_key.x509 is not the official module certificate "
            "(signing_cert_sha256); no record written"
        )
    if hashlib.sha256(span).hexdigest() != lock["signing_cert_sha256"]:
        raise ValueError(
            "the built vmlinux's module-certificate span is not the official certificate "
            "(signing_cert_sha256); no record written"
        )
    return bzimage


# --- the official debs (--mode inputs, inside the container) -------------------------------------


def deb_data_members(path: Path) -> dict[str, bytes]:
    """The regular files of a .deb's ``data.tar`` (an ``ar`` archive; plain, gz, xz or zst
    data member read by the container's tools only when needed)."""

    with path.open("rb") as handle:
        if handle.read(8) != b"!<arch>\n":
            raise ValueError(f"{path} is not a Debian package")
        while True:
            header = handle.read(60)
            if len(header) < 60:
                break
            name = header[:16].decode("ascii").strip().rstrip("/")
            size = int(header[48:58].decode("ascii").strip())
            payload = handle.read(size)
            if size & 1:
                handle.read(1)
            if not name.startswith("data.tar"):
                continue
            if name.endswith(".zst"):
                payload = subprocess.run(  # nosec B603 B607 - fixed argv
                    ["zstd", "-dc"], input=payload, capture_output=True, check=True
                ).stdout
                name = "data.tar"
            with tarfile.open(fileobj=io.BytesIO(payload)) as tar:
                return {
                    member.name.removeprefix("./"): tar.extractfile(member).read()
                    for member in tar.getmembers()
                    if member.isfile()
                }
    raise ValueError(f"{path} carries no data.tar member")


def inner_inputs(
    line: str,
    modules_deb: Path,
    image_deb: Path,
    srctree: Path,
    output: Path,
    *,
    work: Path,
) -> dict:
    """The input step: config, System.map and the official module certificate, written into
    ``output`` only (``work`` is scratch)."""

    modules = deb_data_members(modules_deb)
    image = deb_data_members(image_deb)
    config_name = f"boot/config-{line}"
    map_name = f"boot/System.map-{line}"
    image_name = f"boot/vmlinuz-{line}"
    for members, name, deb in (
        (modules, config_name, modules_deb),
        (modules, map_name, modules_deb),
        (image, image_name, image_deb),
    ):
        if name not in members:
            raise ValueError(f"{deb.name} carries no /{name}")
    vmlinuz = work / f"vmlinuz-{line}"
    vmlinuz.write_bytes(image[image_name])
    extracted = subprocess.run(  # nosec B603 - the source tree's own script
        ["sh", str(srctree / "scripts/extract-vmlinux"), str(vmlinuz)],
        capture_output=True,
        check=False,
    )
    if extracted.returncode != 0 or not extracted.stdout:
        raise ValueError(
            "scripts/extract-vmlinux found no vmlinux in the official image"
        )
    system_map = modules[map_name].decode("ascii")
    der = module_certificate(extracted.stdout, system_map)
    digest = hashlib.sha256(der).hexdigest()
    output.mkdir(parents=True, exist_ok=True)
    (output / INPUT_CONFIG).write_bytes(modules[config_name])
    (output / INPUT_SYSTEM_MAP).write_bytes(modules[map_name])
    (output / CERT_DER).write_bytes(der)
    (output / CERT_SHA256).write_text(digest + "\n", encoding="ascii")
    (output / CERT_PEM).write_text(certificate_pem(der), encoding="ascii")
    record = {
        "schema": INPUTS_RECORD_SCHEMA,
        "line": line,
        "modules_deb_sha256": _sha256_file(modules_deb),
        "image_deb_sha256": _sha256_file(image_deb),
        "config_sha256": hashlib.sha256(modules[config_name]).hexdigest(),
        "system_map_sha256": hashlib.sha256(modules[map_name]).hexdigest(),
        "signing_cert_sha256": digest,
    }
    (output / INPUTS_RECORD).write_text(
        json.dumps(record, sort_keys=True, indent=1) + "\n", encoding="ascii"
    )
    return record


def check_inputs(inputs: Path, lock: dict) -> str:
    """The input step's outputs equal the lock's digests; returns the official config text."""

    config = inputs / INPUT_CONFIG
    if _sha256_file(config) != lock["config_sha256"]:
        raise ValueError("the official config differs from the lock's config_sha256")
    der = (inputs / CERT_DER).read_bytes()
    if hashlib.sha256(der).hexdigest() != lock["signing_cert_sha256"]:
        raise ValueError(
            "the input step's module certificate differs from signing_cert_sha256"
        )
    if (inputs / CERT_PEM).read_text(encoding="ascii") != certificate_pem(der):
        raise ValueError(
            "the module certificate PEM is not the DER's certificate-only PEM"
        )
    return config.read_text(encoding="ascii")


# --- the source package ---------------------------------------------------------------------------


def check_source_package(source: Path, lock: dict) -> str:
    """The .dsc and the files it lists, each at its locked digest; returns the .dsc name."""

    facts = LINES[lock["line"]]
    dsc = source / facts["dsc"]
    if _sha256_file(dsc) != lock["source"]["dsc_sha256"]:
        raise ValueError(f"{dsc.name} differs from the lock's dsc_sha256")
    listed = _dsc_checksums(dsc.read_text(encoding="utf-8"))
    locked = {entry["name"]: entry["sha256"] for entry in lock["source"]["files"]}
    if listed != locked:
        raise ValueError(f"{dsc.name} lists other files than the lock's source.files")
    for name, digest in locked.items():
        if _sha256_file(source / name) != digest:
            raise ValueError(f"{name} differs from its locked sha256")
    return dsc.name


def _dsc_checksums(text: str) -> dict[str, str]:
    checksums: dict[str, str] = {}
    inside = False
    for line in text.splitlines():
        if line.startswith("Checksums-Sha256:"):
            inside = True
            continue
        if inside and line.startswith(" "):
            digest, _size, name = line.split()
            checksums[name] = digest
        elif inside:
            break
    return checksums


# --- the containers -----------------------------------------------------------------------------


def _patch_applier() -> str:
    """The exact-context applier of the checked-firmware recipe (no fuzz, no offset, named
    paths only), reused verbatim apart from its refusal prefix."""

    spec = importlib.util.spec_from_file_location(
        "_firmware_build_reproducible", REPO_ROOT / "firmware/build-reproducible.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    text = module._PATCH_APPLIER
    old = '"amd-sev-checked patch applier: "'
    if text.count(old) != 1:
        raise ValueError("the firmware recipe's patch applier changed shape")
    return text.replace(old, '"kernel patch applier: "')


def patch_plan(lock: dict) -> list[dict]:
    known = KERNEL_PATCHES[lock["line"]]
    prefix = LINES[lock["line"]]["patch_dir"] + "/"
    return [
        {
            "name": entry["path"][len(prefix) :],
            "sha256": entry["sha256"],
            "files": list(known[entry["path"][len(prefix) :]]),
        }
        for entry in lock["patches"]
    ]


def _inner(*arguments: str) -> str:
    return " ".join(
        shlex.quote(item)
        for item in (
            "python3",
            f"{RECIPE_MOUNT}/build-reproducible.py",
            "--inner",
            *arguments,
        )
    )


def build_script(lock: dict, dsc_name: str) -> str:
    """The in-container script of record/reproduce (``set -e``; refusals exit 44/45)."""

    variables = make_variables(lock)
    drivers = variables[: len(DRIVER_VARIABLES)]
    return (
        "set -euo pipefail\n"
        f"cd {BUILD_ROOT}\n"
        f"dpkg-source --no-check -x {shlex.quote(SOURCE_MOUNT + '/' + dsc_name)} "
        f"{shlex.quote(BUILD_TREE)} > /dev/null\n"
        f"cd {BUILD_TREE}\n"
        "python3 - <<'PY'\n" + _patch_applier() + "PY\n"
        # The toolchain identities, before olddefconfig (exit 44 names the tool).
        + _inner("probe", "--lock", LOCK_MOUNT, "--srctree", BUILD_TREE)
        + f" || exit {TOOL_CHECK_EXIT}\n"
        + f"cp {INPUTS_MOUNT}/{INPUT_CONFIG} .config\n"
        + _inner("deviate", "--config", ".config")
        + "\n"
        + f"cp .config {BUILD_ROOT}/expected.config\n"
        + "make "
        + " ".join(shlex.quote(item) for item in drivers)
        + " olddefconfig\n"
        + _inner(
            "config-check",
            "--expected",
            f"{BUILD_ROOT}/expected.config",
            "--actual",
            ".config",
        )
        + f" || exit {CONFIG_CHECK_EXIT}\n"
        + 'make -j"$(nproc)" '
        + " ".join(shlex.quote(item) for item in variables)
        + " bzImage\n"
    )


def inputs_script(line: str, dsc_name: str) -> str:
    """The in-container script of --mode inputs (exit 46 on a refusal)."""

    return (
        "set -euo pipefail\n"
        f"cd {BUILD_ROOT}\n"
        f"dpkg-source --no-check -x {shlex.quote(SOURCE_MOUNT + '/' + dsc_name)} "
        f"{shlex.quote(BUILD_TREE)} > /dev/null\n"
        + _inner(
            "inputs",
            "--line",
            line,
            "--modules-deb",
            f"{DEBS_MOUNT}/modules.deb",
            "--image-deb",
            f"{DEBS_MOUNT}/image.deb",
            "--srctree",
            BUILD_TREE,
            "--output",
            OUTPUT_MOUNT,
            "--work",
            BUILD_ROOT,
        )
        + f" || exit {INPUTS_CHECK_EXIT}\n"
    )


def container_command(
    lock: dict,
    script: str,
    *,
    mounts: list[tuple[str, Path, bool]],
    environment: dict[str, str] | None = None,
) -> list[str]:
    """One offline container run of the line's image as the calling user."""

    argv = [
        "docker",
        "run",
        "--rm",
        "--pull=never",
        "--network=none",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
    ]
    for target, host, readonly in mounts:
        argv += [
            "--mount",
            f"type=bind,src={host},dst={target}" + (",readonly" if readonly else ""),
        ]
    for name, value in sorted({"HOME": BUILD_ROOT, **(environment or {})}.items()):
        argv += ["--env", f"{name}={value}"]
    return argv + [lock["container_image"], "bash", "-c", script]


def _refusal(build_root: Path, code: int) -> ValueError:
    path = build_root / REFUSAL_FILE
    detail = path.read_text(encoding="utf-8").strip() if path.is_file() else ""
    named = {
        TOOL_CHECK_EXIT: "the container's toolchain is not the official config's",
        CONFIG_CHECK_EXIT: "olddefconfig changed the official config",
        INPUTS_CHECK_EXIT: "the input step refused",
    }[code]
    return ValueError(f"{named}: {detail}; no record written")


# --- the inner (in-container) entry -----------------------------------------------------------


def _inner_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="build-reproducible.py --inner")
    parser.add_argument("step", choices=("probe", "deviate", "config-check", "inputs"))
    parser.add_argument("--lock", type=Path)
    parser.add_argument("--srctree", type=Path)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--expected", type=Path)
    parser.add_argument("--actual", type=Path)
    parser.add_argument("--line")
    parser.add_argument("--modules-deb", type=Path)
    parser.add_argument("--image-deb", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--work", type=Path)
    args = parser.parse_args(argv)
    refusal = Path(BUILD_ROOT) / REFUSAL_FILE
    try:
        if args.step == "probe":
            lock = json.loads(args.lock.read_bytes())
            check_probed_versions(lock, probe_tool_versions(lock, args.srctree))
        elif args.step == "deviate":
            args.config.write_text(
                expected_config(args.config.read_text(encoding="ascii")),
                encoding="ascii",
            )
        elif args.step == "config-check":
            check_config(
                args.expected.read_text(encoding="ascii"),
                args.actual.read_text(encoding="ascii"),
            )
        else:
            inner_inputs(
                args.line,
                args.modules_deb,
                args.image_deb,
                args.srctree,
                args.output,
                work=args.work,
            )
    except ValueError as exc:
        try:
            refusal.write_text(str(exc) + "\n", encoding="utf-8")
        except OSError:
            pass
        print(str(exc), file=sys.stderr)
        return 1
    return 0


# --- the host modes -----------------------------------------------------------------------------


def _registry(contract, path: Path | None):
    resolved = contract.builder_keys_path(path)
    return contract.load_builder_keys(resolved) if resolved is not None else None


def _main_declare(args: argparse.Namespace, lock: dict) -> int:
    # Declaring reads only the two build records; no source or container is touched.
    contract = _contract()
    records = [contract.load_document(path) for path in args.record]
    declared = contract.declare_artifact_lock(
        lock,
        records,
        artifact="kernel",
        builder_keys=_registry(contract, args.builder_keys),
        subject={"line": lock["line"]},
    )
    if args.output.exists():
        raise ValueError("refusing to overwrite an existing lock")
    contract.atomic_write(
        args.output,
        (json.dumps(declared, sort_keys=True, separators=(",", ":")) + "\n").encode(),
    )
    return 0


def _main_inputs(args: argparse.Namespace, lock: dict) -> int:
    for name in ("source", "modules_deb", "image_deb"):
        if getattr(args, name) is None:
            raise ValueError(f"--mode inputs needs --{name.replace('_', '-')}")
    dsc_name = check_source_package(args.source.resolve(strict=True), lock)
    for deb in (args.modules_deb, args.image_deb):
        _sha256_file(deb)
    if args.output.exists():
        raise ValueError("refusing to overwrite an existing output directory")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix="kernel-inputs-", dir=args.output.parent
    ) as scratch:
        build_root = Path(scratch) / "build"
        output = Path(scratch) / "output"
        for path in (build_root, output):
            path.mkdir()
        argv = container_command(
            lock,
            inputs_script(lock["line"], dsc_name),
            mounts=[
                (SOURCE_MOUNT, args.source.resolve(), True),
                (f"{DEBS_MOUNT}/modules.deb", args.modules_deb.resolve(), True),
                (f"{DEBS_MOUNT}/image.deb", args.image_deb.resolve(), True),
                (RECIPE_MOUNT, KERNEL_DIR, True),
                (BUILD_ROOT, build_root, False),
                (OUTPUT_MOUNT, output, False),
            ],
            environment={"TZ": "UTC", "LC_ALL": "C"},
        )
        try:
            subprocess.run(argv, check=True)  # nosec B603 - fixed argv
        except subprocess.CalledProcessError as exc:
            if exc.returncode == INPUTS_CHECK_EXIT:
                raise _refusal(build_root, exc.returncode) from exc
            raise
        os.replace(output, args.output)
    return 0


def _main_build(args: argparse.Namespace, lock: dict) -> int:
    """``record`` and ``reproduce``: one offline build container, then the post-build check."""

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
                artifact="kernel",
                builder_keys=registry,
                subject={"line": lock["line"]},
            )
    for name in ("source", "inputs"):
        if getattr(args, name) is None:
            raise ValueError(f"--mode {args.mode} needs --{name}")
    official = check_inputs(args.inputs.resolve(strict=True), lock)
    check_tool_versions_against_config(lock, official)
    expected_config(official)
    dsc_name = check_source_package(args.source.resolve(strict=True), lock)
    script = build_script(lock, dsc_name)
    patches = KERNEL_DIR / LINES[lock["line"]]["patch_dir"]
    if not patches.is_dir():
        raise ValueError(
            f"the line's patch directory {patches} is missing; no build started"
        )
    if args.output.exists():
        raise ValueError("refusing to overwrite an existing output directory")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix="kernel-reproduction-", dir=args.output.parent
    ) as scratch:
        build_root = Path(scratch) / "build"
        build_root.mkdir()
        lock_copy = Path(scratch) / "lock.json"
        lock_copy.write_bytes(json.dumps(lock, sort_keys=True).encode("ascii"))
        environment = kbuild_environment(lock)
        environment["CHUTES_PATCH_DIR"] = PATCH_MOUNT
        environment["CHUTES_PATCH_PLAN"] = json.dumps(
            patch_plan(lock), sort_keys=True, separators=(",", ":")
        )
        argv = container_command(
            lock,
            script,
            mounts=[
                (SOURCE_MOUNT, args.source.resolve(), True),
                (INPUTS_MOUNT, args.inputs.resolve(), True),
                (RECIPE_MOUNT, KERNEL_DIR, True),
                (PATCH_MOUNT, patches, True),
                (LOCK_MOUNT, lock_copy, True),
                (BUILD_ROOT, build_root, False),
            ],
            environment=environment,
        )
        try:
            subprocess.run(argv, check=True)  # nosec B603 - fixed argv
        except subprocess.CalledProcessError as exc:
            if exc.returncode in (TOOL_CHECK_EXIT, CONFIG_CHECK_EXIT):
                raise _refusal(build_root, exc.returncode) from exc
            raise
        bzimage = post_build_check(build_root / "linux", lock)
        output_sha256 = hashlib.sha256(bzimage).hexdigest()
        if args.mode == "reproduce" and output_sha256 != lock["expected_sha256"]:
            raise ValueError("rebuilt bzImage differs; it is not reproduced")
        publish = Path(scratch) / "publish"
        publish.mkdir()
        (publish / f"vmlinuz-{lock['line']}").write_bytes(bzimage)
        if args.mode == "record":
            record = contract.sign_artifact_record(
                {
                    "artifact": "kernel",
                    "line": lock["line"],
                    "inputs_sha256": contract.artifact_inputs_sha256(lock),
                    "output_sha256": output_sha256,
                },
                signing_key=args.signing_key,
                builder_public_key=args.builder_public_key,
            )
            (publish / RECORD_NAME).write_bytes(contract.canonical_bytes(record))
        os.replace(publish, args.output)
        shutil.rmtree(build_root, ignore_errors=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["--inner"]:
        return _inner_main(argv[1:])
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--mode", choices=MODES, required=True)
    parser.add_argument("--lock", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--source", type=Path, help="the directory holding the line's source package"
    )
    parser.add_argument(
        "--inputs", type=Path, help="record/reproduce: --mode inputs' output"
    )
    parser.add_argument(
        "--modules-deb", type=Path, help="inputs: the linux-modules deb"
    )
    parser.add_argument("--image-deb", type=Path, help="inputs: the linux-image deb")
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
    args = parser.parse_args(argv)
    lock = validate_lock(json.loads(args.lock.read_bytes()), args.mode)
    if args.mode == "declare":
        return _main_declare(args, lock)
    if args.mode == "inputs":
        return _main_inputs(args, lock)
    return _main_build(args, lock)


if __name__ == "__main__":
    raise SystemExit(main())
