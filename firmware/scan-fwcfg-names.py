#!/usr/bin/env python3
"""List every fw_cfg name an AmdSev firmware build can consume.

The checking firmware's rule: each fw_cfg item it consumes is folded into the transcript and
checked before its effect is used, or its use before the check is recorded as harmless
(``firmware/amd-sev-checked-fwcfg-names.json``). This tool lists the names passed to
``QemuFwCfgFindFile``,
``QemuFwCfgSelectItem`` and ``QemuFwCfgParse*`` -- string literals that name a fw_cfg file and
the fixed ``QemuFwCfgItem*`` selectors -- in the C sources of the modules and library instances
a build compiles, read in one of two modes:

- ``dsc`` (over-approximating; run read-only over the fetched edk2 tree): every
  component and every library instance any section of the DSC (and its ``!include`` files)
  maps;
- ``report`` (the actual build, inside the recipe's build container): every ``.inf`` the
  edk2 build report (``build -y <report> -Y LIBRARY``) names.

Within each module's ``[Sources]`` the scan collects, after removing comments, every string
literal shaped like a fw_cfg file name (``etc/…``, ``opt/…``, ``genroms/…``, ``bootorder``, …)
and every ``QemuFwCfgItem*`` identifier, so a name passed through a macro, a table or a format
string is found too (an over-approximation of the call sites). In both modes it also collects
the fw_cfg-shaped string literals of the DSC and every file it ``!include``s: a name a module
takes from a fixed-at-build PCD (``FixedPcdGetPtr``, e.g. ``UefiDriverEntryPointFwCfgOverrideLib``'s
``PcdEntryPointOverrideFwCfgVarName``) lives only there, and the ``LIBRARY`` build report lists
no PCD value.

DSC conditionals are ignored -- every branch is read -- except a branch that a build define
given with ``-D NAME=VALUE`` decides: the build's own ``-D`` flags (``build -D``) override the
DSC's ``DEFINE`` (BaseTools ``MetaFileParser`` applies the command-line macros last), so an
``!if $(NAME) == TRUE`` or ``!= TRUE`` (``FALSE`` alike) whose ``NAME`` is such a define is
decided exactly, and the branch it rules out -- with its components, library mappings,
``!include`` lines and PCD values -- is not read. The ``amd-sev-checked`` recipe passes its
locked build flags (``-D SDCARD_ENABLE=FALSE``) to both the build and this scan. With
``--names`` the result is compared with the committed list
(``firmware/amd-sev-checked-fwcfg-names.json``): a name or selector outside it refuses by name
(exit 3). Standard library only; the tree is only read.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

NAMES_SCHEMA = "chutes.amd-sev-checked-fwcfg-names.v1"
OUTSIDE_EXIT = 3
_INF = re.compile(r"(?<![\w$./-])([A-Za-z0-9_$().\-/]+\.inf)\b")
_SELECTOR = re.compile(r"\bQemuFwCfgItem[A-Z]\w*\b")
_LITERAL = re.compile(r'"((?:[^"\\\n]|\\.)*)"')
_FWCFG_NAME = re.compile(
    r"(?:(?:etc|opt|genroms|vgaroms)/[\x21-\x7e]+|bootorder|BootMenu|bios-geometry)"
)
_SOURCE_SUFFIXES = (".c", ".h")
_DIRECTIVE = re.compile(r"!(if|ifdef|ifndef|elseif|else|endif)\b\s*(.*)$")
_DECIDABLE = re.compile(r"\$\(([A-Z][A-Z0-9_]*)\)\s*(==|!=)\s*([A-Za-z]+)")
_DEFINE = re.compile(r"([A-Z][A-Z0-9_]*)=(\S+)")
_BOOLEANS = {"TRUE": True, "FALSE": False}


def strip_comments(text: str) -> str:
    """C source with ``/* */`` and ``//`` comments blanked, string and char literals kept."""

    out = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char in "\"'":
            quote = char
            out.append(char)
            index += 1
            while index < length and text[index] != quote and text[index] != "\n":
                if text[index] == "\\" and index + 1 < length:
                    out.append(text[index : index + 2])
                    index += 2
                    continue
                out.append(text[index])
                index += 1
            if index < length and text[index] == quote:
                out.append(quote)
                index += 1
            continue
        if text.startswith("/*", index):
            end = text.find("*/", index + 2)
            end = length if end < 0 else end + 2
            out.append("".join("\n" if c == "\n" else " " for c in text[index:end]))
            index = end
            continue
        if text.startswith("//", index):
            end = text.find("\n", index)
            index = length if end < 0 else end
            continue
        out.append(char)
        index += 1
    return "".join(out)


def scan_source(text: str) -> tuple[set[str], set[str]]:
    """The fw_cfg-shaped string literals and the ``QemuFwCfgItem*`` selectors of one file."""

    code = strip_comments(text)
    names = {
        match.group(1)
        for match in _LITERAL.finditer(code)
        if _FWCFG_NAME.fullmatch(match.group(1))
    }
    selectors = set(_SELECTOR.findall(code))
    return names, selectors


def _section_lines(text: str):
    section = None
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue
        yield section, line


def inf_sources(root: Path, inf: str) -> list[str]:
    """The ``.c``/``.h`` files of every ``[Sources*]`` section of one module or library."""

    path = root / inf
    if not path.is_file():
        return []
    base = Path(inf).parent
    sources = []
    for section, line in _section_lines(path.read_text(errors="replace")):
        if section is None or not section.split(".")[0].strip().lower() == "sources":
            continue
        name = line.split("|", 1)[0].strip()
        if name.endswith(_SOURCE_SUFFIXES):
            sources.append(str(base / name))
    return sources


def parse_defines(values: list[str]) -> dict[str, str]:
    """``-D NAME=VALUE`` build defines (edk2's ``build -D`` form), each name once."""

    defines: dict[str, str] = {}
    for value in values:
        match = _DEFINE.fullmatch(value)
        if match is None:
            raise ValueError(f"a build define is NAME=VALUE, not {value!r}")
        if match.group(1) in defines:
            raise ValueError(f"build define {match.group(1)} is given twice")
        defines[match.group(1)] = match.group(2)
    return defines


def decide(expression: str, defines: dict[str, str]) -> bool | None:
    """An ``!if``/``!elseif`` condition a build define decides, else ``None`` (read both).

    Only ``$(NAME) == V`` and ``$(NAME) != V`` with ``NAME`` among ``defines`` and both sides
    ``TRUE``/``FALSE`` are decided; every other condition stays an over-approximation.
    """

    match = _DECIDABLE.fullmatch(expression.strip())
    if match is None or match.group(1) not in defines:
        return None
    left = _BOOLEANS.get(defines[match.group(1)].upper())
    right = _BOOLEANS.get(match.group(3).upper())
    if left is None or right is None:
        return None
    return (left == right) if match.group(2) == "==" else (left != right)


def dsc_lines(
    root: Path,
    dsc: str,
    defines: dict[str, str],
    unresolved: list[str],
    seen: set[str],
):
    """``(file, line)`` for every line of the DSC and its ``!include`` files a build with
    ``defines`` can read (comments removed; directives and ``!include`` lines consumed).

    ``seen`` collects the DSC files read (the DSC itself and every ``!include``d file).
    """

    if dsc in seen:
        return
    seen.add(dsc)
    path = root / dsc
    if not path.is_file():
        unresolved.append(dsc)
        return
    # One frame per open conditional: [enclosing active, a branch surely taken, active].
    stack: list[list[bool]] = []
    for raw in path.read_text(errors="replace").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        active = stack[-1][2] if stack else True
        directive = _DIRECTIVE.match(line)
        if directive is not None:
            kind, expression = directive.groups()
            if kind in ("if", "ifdef", "ifndef"):
                decided = decide(expression, defines) if kind == "if" else None
                stack.append([active, decided is True, active and decided is not False])
            elif not stack:
                unresolved.append(f"{dsc}: !{kind} without !if")
            elif kind == "elseif":
                frame = stack[-1]
                decided = None if frame[1] else decide(expression, defines)
                frame[2] = frame[0] and not frame[1] and decided is not False
                frame[1] = frame[1] or decided is True
            elif kind == "else":
                frame = stack[-1]
                frame[2] = frame[0] and not frame[1]
                frame[1] = True
            else:
                stack.pop()
            continue
        if not active:
            continue
        if line.startswith("!include"):
            target = line.split(None, 1)[1].strip() if " " in line else ""
            if not target or "$(" in target:
                unresolved.append(target or line)
            else:
                yield from dsc_lines(root, target, defines, unresolved, seen)
            continue
        yield dsc, line


def dsc_infs(
    root: Path,
    dsc: str,
    unresolved: list[str],
    seen: set[str] | None = None,
    defines: dict[str, str] | None = None,
) -> set[str]:
    """Every ``.inf`` a DSC names in any section it can read (includes followed)."""

    infs: set[str] = set()
    for _file, line in dsc_lines(
        root, dsc, defines or {}, unresolved, set() if seen is None else seen
    ):
        for match in _INF.finditer(line):
            candidate = match.group(1)
            if "$(" in candidate:
                unresolved.append(candidate)
            else:
                infs.add(candidate)
    return infs


def dsc_literal_names(
    root: Path,
    dsc: str,
    unresolved: list[str],
    defines: dict[str, str] | None = None,
) -> dict[str, set[str]]:
    """The fw_cfg-shaped string literals (PCD values) of the DSC lines a build can read."""

    names: dict[str, set[str]] = {}
    for file, line in dsc_lines(root, dsc, defines or {}, unresolved, set()):
        for match in _LITERAL.finditer(line):
            if _FWCFG_NAME.fullmatch(match.group(1)):
                names.setdefault(match.group(1), set()).add(file)
    return names


def report_infs(root: Path, report: str) -> set[str]:
    """Every ``.inf`` the edk2 build report names, relative to the edk2 root."""

    prefix = str(root.resolve()).rstrip("/") + "/"
    infs = set()
    for match in re.finditer(r"(\S+\.inf)\b", report):
        candidate = match.group(1).replace("\\", "/")
        if candidate.startswith(prefix):
            candidate = candidate[len(prefix) :]
        infs.add(candidate.lstrip("/"))
    return infs


def scan(
    root: Path, infs: set[str], dsc_names: dict[str, set[str]] | None = None
) -> dict:
    names: dict[str, set[str]] = {
        name: set(sources) for name, sources in (dsc_names or {}).items()
    }
    selectors: dict[str, set[str]] = {}
    for inf in sorted(infs):
        for source in inf_sources(root, inf):
            path = root / source
            if not path.is_file():
                continue
            found_names, found_selectors = scan_source(path.read_text(errors="replace"))
            for name in found_names:
                names.setdefault(name, set()).add(source)
            for selector in found_selectors:
                selectors.setdefault(selector, set()).add(source)
    return {
        "modules": sorted(infs),
        "names": [
            {"name": name, "sources": sorted(sources)}
            for name, sources in sorted(names.items())
        ],
        "selectors": [
            {"name": name, "sources": sorted(sources)}
            for name, sources in sorted(selectors.items())
        ],
    }


def load_committed(path: Path) -> dict:
    document = json.loads(path.read_bytes())
    if (
        not isinstance(document, dict)
        or document.get("schema") != NAMES_SCHEMA
        or document.get("version") != 1
        or not isinstance(document.get("names"), list)
        or not isinstance(document.get("selectors"), list)
    ):
        raise ValueError(f"{path} is not a {NAMES_SCHEMA} list")
    return document


def outside(result: dict, committed: dict) -> list[str]:
    """Every found name or selector the committed list does not carry."""

    listed_names = {entry["name"] for entry in committed["names"]}
    listed_selectors = {entry["name"] for entry in committed["selectors"]}
    missing = [
        f"name {entry['name']} ({', '.join(entry['sources'])})"
        for entry in result["names"]
        if entry["name"] not in listed_names
    ]
    missing += [
        f"selector {entry['name']} ({', '.join(entry['sources'])})"
        for entry in result["selectors"]
        if entry["name"] not in listed_selectors
    ]
    return missing


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="mode", required=True)
    dsc = sub.add_parser("dsc", help="over-approximate from the DSC")
    dsc.add_argument("--edk2", type=Path, required=True)
    dsc.add_argument("--dsc", default="OvmfPkg/AmdSev/AmdSevX64.dsc")
    report = sub.add_parser("report", help="the actual build's report")
    report.add_argument("--edk2", type=Path, required=True)
    report.add_argument("--report", type=Path, required=True)
    report.add_argument(
        "--dsc",
        default="OvmfPkg/AmdSev/AmdSevX64.dsc",
        help="the built DSC, read for the PCD-valued names the report does not list",
    )
    for each in (dsc, report):
        each.add_argument(
            "--names", type=Path, help="the committed list to compare with"
        )
        each.add_argument("--output", type=Path, help="write the scan as JSON")
        each.add_argument(
            "-D",
            dest="defines",
            action="append",
            default=[],
            metavar="NAME=VALUE",
            help="a build define of the build (edk2 build -D): decides its conditionals",
        )
    args = parser.parse_args(argv)
    defines = parse_defines(args.defines)
    unresolved: list[str] = []
    dsc_files: set[str] = set()
    infs = dsc_infs(args.edk2, args.dsc, unresolved, dsc_files, defines)
    if args.mode == "report":
        infs = report_infs(args.edk2, args.report.read_text(errors="replace"))
    dsc_names = dsc_literal_names(args.edk2, args.dsc, [], defines)
    result = {
        "mode": args.mode,
        "defines": dict(sorted(defines.items())),
        "dsc_files": sorted(dsc_files),
        **scan(args.edk2, infs, dsc_names),
        "unresolved": unresolved,
    }
    text = json.dumps(result, indent=1, sort_keys=True) + "\n"
    if args.output is not None:
        args.output.write_text(text)
    else:
        sys.stdout.write(text)
    if args.names is not None:
        missing = outside(result, load_committed(args.names))
        if missing:
            for entry in missing:
                print(f"fw_cfg {entry} is outside the committed list", file=sys.stderr)
            return OUTSIDE_EXIT
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
