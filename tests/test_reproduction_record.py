import copy
import hashlib
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "guest-tools/scripts"))
import reproduction_contract as contract  # noqa: E402
from builder_keys_testkit import (  # noqa: E402
    CosignKey,
    cosign_environment,
    write_registry,
)

# Real identities of the tools each build class runs: a build host's qemu-system-x86 and its
# .deb, the committed firmware files, a digest-pinned tdx-measure image and the sev-snp-measure
# 0.0.13 wheel; for GCP, the build guest's SeaBIOS. A class names only its own measurement tool,
# never a placeholder.
QEMU = {
    "package": "qemu-system-x86",
    "package_version": "1:8.2.2+ds-0ubuntu1.18",
    "binary_sha256": "8a35ccba41582fc6c38b9df85fc9e35fa1d42f414d2d7d8090ee9b2f5e7c0854",
    "deb_sha256": "14602e262627adac030329d2cecfee5f6c0938b34566ff2ea2d4c9a9eb02430d",
    "reproduced": False,
}
FIRMWARE = {
    "tdx": {
        "filename": "OVMF.inteltdx.fd",
        "sha256": "01731a86fa3665caccaa4a1906cdd9276b0a53fc5921dbcc70970219ac942169",
        "edk2_tag": "edk2-stable202605",
        # The one field that may read not-declared (TOOLCHAIN_FIELD_EXCEPTIONS): a TDVF whose
        # firmware-input record names no edk2 commit.
        "edk2_commit": "not-declared",
        "reproduced": False,
    },
    "sev-snp": {
        "filename": "OVMF.amdsev.fd",
        "sha256": "5ad8f261368a1f85110e2ce67d56b2a03962963c7c10d23dcabc8cd05a7aca55",
        "edk2_tag": "edk2-stable202605",
        "edk2_commit": "b03a21a63e3bd001f52c527e5a57feddb53a690b",
        "reproduced": False,
    },
    # GCP: the build guest's firmware, which has no edk2 identity.
    "gcp": {
        "filename": "/usr/share/seabios/bios-256k.bin",
        "sha256": "1a9ea4f17bcfb27bda5728e2c21d9fa074cf7947b9b4910bb28213a735c96735",
        "reproduced": False,
    },
}
MEASURE_TOOLS = {
    ("tdx", "bare-metal"): {
        "tdx_measure_image_digest": (
            "af306cfa71d987911a781c37b59d7d67d934f49684058f96cf72079c3626bfe0"
        ),
        "tdx_measure_commit": "2d1c988fb84d5112d8bf22c1f96d2332c7c49043",
    },
    ("sev-snp", "bare-metal"): {
        "sev_snp_measure": {
            "version": "0.0.13",
            "wheel_sha256": (
                "feda1aebe69dcbf38e9c636ed1d082bb7dc741fc6969f197d39faddb72b2762d"
            ),
        },
    },
    ("tdx", "gcp"): {},
    ("sev-snp", "gcp"): {},
}
CLASSES = sorted(MEASURE_TOOLS)


def toolchain(tee_type="tdx", provider="bare-metal"):
    """The toolchain a ``provider`` ``tee_type`` build records."""

    return {
        "qemu": dict(QEMU),
        "firmware": dict(FIRMWARE[tee_type if provider == "bare-metal" else provider]),
        "rootfs_reconstructor_version": "1",
        **copy.deepcopy(MEASURE_TOOLS[(tee_type, provider)]),
    }


def record(builder, *, key_sha256=None, tee_type="tdx", provider="bare-metal"):
    return {
        "schema": "chutes.build-record.v1",
        "version": 1,
        "builder_id": builder,
        "environment_digest": "1" * 64,
        "built_at": "2026-09-11T00:00:00Z",
        "source": {
            "repository": "fixture",
            "commit": "1" * 40,
            "source_manifest_sha256": "2" * 64,
            "generated_allowlist_sha256": "3" * 64,
            "launch_public_key_id": "fixture-key",
            "launch_key_epoch": 1,
        },
        "build_inputs": {
            "lock_sha256": "4" * 64,
            "apt_snapshot": "fixture-frozen",
            "base_image_sha256": "5" * 64,
            "toolchain": toolchain(tee_type, provider),
        },
        # A binding is one of the two schemas (here the GPU cache binding).
        "binding": {
            "schema": "chutes.gpu-build-cache-binding",
            "version": 1,
            "source_manifest_sha256": "2" * 64,
            "build_inputs_sha256": "4" * 64,
        },
        "artifacts": {name: "b" * 64 for name in contract.REQUIRED_ARTIFACTS},
        "dev_overlays_applied": False,
        # The builder's own key (a synthetic digest unless signed for real).
        "builder_public_key_sha256": key_sha256
        or hashlib.sha256(f"builder key {builder}".encode()).hexdigest(),
    }


def pair(builder, **overrides):
    """A ``(record, record_signature)`` pair for structural cases (signature unverified)."""

    return record(builder, **overrides), f"synthetic-signature-{builder}"


@pytest.fixture(scope="module")
def keys(tmp_path_factory):
    """Real cosign keys for builders a and b, the comparison key and their registry."""

    directory = tmp_path_factory.mktemp("builder-keys")
    a, b = CosignKey(directory, "a"), CosignKey(directory, "b")
    comparison = CosignKey(directory, "comparison")
    path = write_registry(directory / "builder-keys.json", [("a", a), ("b", b)])
    return SimpleNamespace(
        a=a,
        b=b,
        comparison=comparison,
        path=path,
        registry=contract.load_builder_keys(path),
        scratch=directory / "scratch",
    )


@pytest.fixture(autouse=True)
def _cosign_on_path(monkeypatch):
    """The reproduction tools run ``cosign`` from PATH: the test binary first."""

    monkeypatch.setenv("PATH", cosign_environment()["PATH"])
    monkeypatch.setenv("COSIGN_PASSWORD", "")


def signed(keys, row):
    """Sign ``row`` with its builder's real key (the record names that key first)."""

    key = getattr(keys, row["builder_id"])
    row["builder_public_key_sha256"] = key.spki_sha256
    return row, key.sign_record(row, keys.scratch)


def verify(keys, comparison, **kwargs):
    return contract.validate_reproduction(
        comparison,
        builder_keys=keys.registry,
        comparison_public_key=keys.comparison.public,
        **kwargs,
    )


def test_two_distinct_builders_with_identical_toolchain_required(keys):
    result = contract.compare_records(
        [signed(keys, record("a")), signed(keys, record("b"))]
    )
    assert verify(keys, result)["matched"] is True
    assert (
        result["builders"][0]["environment_digest"]
        == result["builders"][1]["environment_digest"]
    )
    with pytest.raises(ValueError, match="distinct"):
        contract.compare_records([pair("a"), pair("a")])
    # Two builder ids under one key are one builder.
    same = record("a")["builder_public_key_sha256"]
    with pytest.raises(ValueError, match="two distinct builder keys"):
        contract.compare_records([pair("a"), pair("b", key_sha256=same)])
    with pytest.raises(ValueError, match="builder signature"):
        contract.compare_records([(record("a"), ""), pair("b")])


@pytest.mark.parametrize(
    "field", ["environment_digest", "source", "build_inputs", "binding"]
)
def test_input_drift_refused(field):
    (a, sa), (b, sb) = pair("a"), pair("b")
    if field == "environment_digest":
        b[field] = "c" * 64
    elif field == "source":
        b[field]["commit"] = "c" * 40
    elif field == "build_inputs":
        b[field]["lock_sha256"] = "c" * 64
    else:
        b[field]["source_manifest_sha256"] = "c" * 64
    with pytest.raises(ValueError):
        contract.compare_records([(a, sa), (b, sb)])


def test_artifact_mismatch_is_terminal_unpublishable(keys):
    a, b = record("a"), record("b")
    b["artifacts"]["qcow2"] = "c" * 64
    result = contract.compare_records([signed(keys, a), signed(keys, b)])
    assert result["matched"] is False
    with pytest.raises(ValueError, match="mismatched"):
        verify(keys, result)


def test_stale_reproduction_record_rejected_after_rebuild(keys):
    result = contract.compare_records(
        [signed(keys, record("a")), signed(keys, record("b"))]
    )
    with pytest.raises(ValueError, match="stale reproduction artifact"):
        verify(keys, result, artifacts={"qcow2": "c" * 64})
    with pytest.raises(ValueError, match="stale reproduction source"):
        verify(keys, result, source_manifest_sha256="c" * 64)


def _cpu_binding(*, debug_build=False, dev_identity=False):
    return {
        "schema": "chutes.cpu-build-binding",
        "version": 1,
        "build_inputs_sha256": "4" * 64,
        "trust_anchors_sha256": "c" * 64,
        "debug_build": debug_build,
        "dev_identity": dev_identity,
    }


@pytest.mark.parametrize(
    "development",
    [
        {"extra_vars_sha256": ["c" * 64]},
        _cpu_binding(debug_build=True),
        # A CPU image that trusts Chutes' development environment is a development build.
        _cpu_binding(dev_identity=True),
    ],
    ids=["gpu-overlay", "cpu-debug", "cpu-dev-identity"],
)
def test_development_binding_cannot_be_misreported_or_published(keys, development):
    a, b = record("a"), record("b")
    for row in (a, b):
        if development.get("schema") == "chutes.cpu-build-binding":
            row["binding"] = dict(development)
        else:
            row["binding"].update(development)
    with pytest.raises(ValueError, match="posture"):
        contract.compare_records([(a, "s"), (b, "s")])
    for row in (a, b):
        row["dev_overlays_applied"] = True
    comparison = contract.compare_records([signed(keys, a), signed(keys, b)])
    with pytest.raises(ValueError, match="never publishable"):
        verify(keys, comparison)
    assert verify(keys, comparison, allow_dev=True)["dev_overlays_applied"]


def test_a_binding_of_an_unknown_schema_is_refused():
    clean = record("a")
    clean["binding"] = _cpu_binding()
    assert contract.validate_build_record(clean)["dev_overlays_applied"] is False
    for binding in (
        {"source_manifest_sha256": "2" * 64},
        {**record("a")["binding"], "schema": "chutes.other-binding"},
        {**record("a")["binding"], "debug_build": True},
        {**_cpu_binding(), "extra_vars_sha256": ["c" * 64]},
        {**_cpu_binding(), "dev_identity": "true"},
    ):
        a = record("a")
        a["binding"] = binding
        with pytest.raises(ValueError, match="binding"):
            contract.validate_build_record(a)


def test_wrapper_tampering_rejected(keys):
    result = contract.compare_records([pair("a"), pair("b")])
    result["builders"][0]["builder_id"] = "forged"
    with pytest.raises(ValueError, match="inconsistent"):
        verify(keys, result)


def test_missing_artifact_or_inputs_refused():
    a = record("a")
    del a["artifacts"]["rootfs_manifest"]
    with pytest.raises(ValueError, match="coverage"):
        contract.validate_build_record(a)
    a = record("a")
    del a["build_inputs"]["toolchain"]["qemu"]["deb_sha256"]
    with pytest.raises(ValueError):
        contract.validate_build_record(a)
    a = record("a")
    del a["builder_public_key_sha256"]
    with pytest.raises(ValueError, match="build record"):
        contract.validate_build_record(a)


def test_image_match_does_not_claim_tool_reproduction():
    a = record("a")
    a["build_inputs"]["toolchain"]["qemu"]["reproduced"] = True
    with pytest.raises(ValueError, match="separate qualification"):
        contract.validate_build_record(a)


def _toolchain_leaves(chain, prefix=()):
    for key, value in sorted(chain.items()):
        if isinstance(value, dict):
            yield from _toolchain_leaves(value, prefix + (key,))
        elif key != "reproduced":
            yield prefix + (key,)


def _set_leaf(chain, path, value):
    for key in path[:-1]:
        chain = chain[key]
    chain[path[-1]] = value


@pytest.mark.parametrize(
    ("build_class", "path"),
    [
        (build_class, path)
        for build_class in CLASSES
        for path in _toolchain_leaves(toolchain(*build_class))
    ],
    ids=lambda value: "/".join(value) if isinstance(value, tuple) else value,
)
def test_not_applicable_is_refused_in_every_required_toolchain_field(build_class, path):
    row = record("a", tee_type=build_class[0], provider=build_class[1])
    contract.validate_build_record(copy.deepcopy(row))
    _set_leaf(row["build_inputs"]["toolchain"], path, "not-applicable")
    with pytest.raises(ValueError, match="toolchain"):
        contract.validate_build_record(row)


DIGEST_FIELDS = [
    ("qemu", "binary_sha256"),
    ("qemu", "deb_sha256"),
    ("firmware", "sha256"),
    ("tdx_measure_image_digest",),
    ("sev_snp_measure", "wheel_sha256"),
]


@pytest.mark.parametrize("path", DIGEST_FIELDS, ids="/".join)
@pytest.mark.parametrize(
    "value",
    [
        "sha256:" + "a" * 64,
        "A" * 64,
        "a" * 63,
        "a" * 65,
        "not-declared",
        "",
        None,
        0,
    ],
)
def test_a_toolchain_digest_is_exactly_64_lowercase_hex(path, value):
    build_class = (
        ("sev-snp", "bare-metal")
        if path[0] == "sev_snp_measure"
        else ("tdx", "bare-metal")
    )
    row = record("a", tee_type=build_class[0], provider=build_class[1])
    _set_leaf(row["build_inputs"]["toolchain"], path, value)
    with pytest.raises(ValueError, match="SHA-256"):
        contract.validate_build_record(row)


@pytest.mark.parametrize(
    "value", ["not-applicable", "b" * 39, "B" * 40, "b" * 64, "v1.0", ""]
)
def test_the_tdx_measure_commit_is_a_40_hex_commit_id(value):
    row = record("a")
    row["build_inputs"]["toolchain"]["tdx_measure_commit"] = value
    with pytest.raises(ValueError, match="tdx_measure_commit"):
        contract.validate_build_record(row)


@pytest.mark.parametrize("build_class", CLASSES, ids="/".join)
def test_a_valid_record_of_each_class_passes(build_class, keys):
    tee_type, provider = build_class
    rows = [
        record(builder, tee_type=tee_type, provider=provider) for builder in ("a", "b")
    ]
    result = contract.compare_records([signed(keys, row) for row in rows])
    assert verify(keys, result)["matched"] is True
    chain = result["builders"][0]["record"]["build_inputs"]["toolchain"]
    assert set(chain) == contract.COMMON_TOOL_KEYS | set(MEASURE_TOOLS[build_class])
    contract.require_class_toolchain(
        chain, {"tee_type": tee_type, "provider": provider}
    )


def test_a_placeholder_for_the_unused_measurement_tool_is_refused():
    """Records that name both measurement tools, the unused one as not-applicable."""

    tdx = record("a")
    tdx["build_inputs"]["toolchain"]["sev_snp_measure"] = {
        "version": "not-applicable",
        "wheel_sha256": "not-applicable",
    }
    snp = record("a", tee_type="sev-snp")
    snp["build_inputs"]["toolchain"].update(
        tdx_measure_image_digest="not-applicable", tdx_measure_commit="not-applicable"
    )
    for row in (tdx, snp):
        with pytest.raises(ValueError, match="exactly its class's measurement tool"):
            contract.validate_build_record(row)


@pytest.mark.parametrize(
    "keys_present",
    [
        # both measurement tools, even with real digests
        {"tdx_measure_image_digest", "tdx_measure_commit", "sev_snp_measure"},
        # half of the TDX tool
        {"tdx_measure_image_digest"},
        {"tdx_measure_commit"},
        # a tool the record grammar does not know
        {"snp_measure_binary_sha256"},
    ],
    ids=["both-tools", "tdx-image-only", "tdx-commit-only", "unknown-tool"],
)
def test_a_toolchain_names_one_whole_class_tool_set(keys_present):
    chain = toolchain("tdx", "gcp")
    every = {
        **MEASURE_TOOLS[("tdx", "bare-metal")],
        **MEASURE_TOOLS[("sev-snp", "bare-metal")],
        "snp_measure_binary_sha256": "c" * 64,
    }
    chain.update({key: copy.deepcopy(every[key]) for key in keys_present})
    row = record("a")
    row["build_inputs"]["toolchain"] = chain
    with pytest.raises(ValueError, match="exactly its class's measurement tool"):
        contract.validate_build_record(row)
    for common in sorted(contract.COMMON_TOOL_KEYS):
        row = record("a")
        del row["build_inputs"]["toolchain"][common]
        with pytest.raises(ValueError, match="exactly its class's measurement tool"):
            contract.validate_build_record(row)


@pytest.mark.parametrize("chain_class", CLASSES, ids="/".join)
@pytest.mark.parametrize("provenance_class", CLASSES, ids="/".join)
def test_a_record_names_only_the_measurement_tool_of_its_provenance_class(
    chain_class, provenance_class
):
    chain = toolchain(*chain_class)
    provenance = dict(zip(("tee_type", "provider"), provenance_class))
    if MEASURE_TOOLS[chain_class].keys() == MEASURE_TOOLS[provenance_class].keys():
        contract.require_class_toolchain(chain, provenance)
    else:
        with pytest.raises(ValueError, match="names the measurement tool"):
            contract.require_class_toolchain(chain, provenance)


@pytest.mark.parametrize(
    "provenance",
    [{}, {"tee_type": "tdx"}, {"tee_type": "sev", "provider": "bare-metal"}],
)
def test_a_provenance_without_a_known_class_is_refused(provenance):
    with pytest.raises(ValueError, match="no build class"):
        contract.require_class_toolchain(toolchain(), provenance)


# Every placeholder word, and spellings of them that differ only in case, spacing or "_".
PLACEHOLDER_VALUES = sorted(contract.TOOLCHAIN_PLACEHOLDERS) + [
    "N/A",
    " Not Declared ",
    "not_applicable",
    "Not-Applicable",
    "TBD",
    "Unknown",
    "NONE",
    "\t-\t",
    "   ",
]
FIELD_CASES = [
    (build_class, path)
    for build_class in CLASSES
    for path in _toolchain_leaves(toolchain(*build_class))
]


def _class_id(value):
    return "/".join(value)


@pytest.mark.parametrize(("build_class", "path"), FIELD_CASES, ids=_class_id)
def test_every_placeholder_word_is_refused_in_each_toolchain_field(build_class, path):
    exception = contract.TOOLCHAIN_FIELD_EXCEPTIONS.get(build_class, {}).get(path, ())
    for value in PLACEHOLDER_VALUES:
        row = record("a", tee_type=build_class[0], provider=build_class[1])
        _set_leaf(row["build_inputs"]["toolchain"], path, value)
        if value in exception:
            contract.validate_build_record(row)
            continue
        with pytest.raises(ValueError, match="toolchain"):
            contract.validate_build_record(row)


def test_not_declared_is_allowed_only_in_the_bare_metal_tdx_edk2_commit():
    """A bare-metal TDX build record may name the TDVF's edk2 commit as not-declared: that exact
    value is accepted in that one field of that one class, nowhere else."""

    assert contract.TOOLCHAIN_FIELD_EXCEPTIONS == {
        ("tdx", "bare-metal"): {
            ("firmware", "edk2_commit"): frozenset({"not-declared"})
        }
    }
    tdx = record("a")
    assert tdx["build_inputs"]["toolchain"]["firmware"]["edk2_commit"] == "not-declared"
    contract.validate_build_record(tdx)
    # The exact spelling only.
    for spelling in ("Not-Declared", " not-declared", "not_declared", "not declared"):
        row = record("a")
        row["build_inputs"]["toolchain"]["firmware"]["edk2_commit"] = spelling
        with pytest.raises(ValueError, match="edk2_commit"):
            contract.validate_build_record(row)
    # Not in the SEV-SNP firmware's commit, whose commit is known.
    snp = record("a", tee_type="sev-snp")
    snp["build_inputs"]["toolchain"]["firmware"]["edk2_commit"] = "not-declared"
    with pytest.raises(ValueError, match="edk2_commit"):
        contract.validate_build_record(snp)
    # Not in any other TDX field.
    for path in _toolchain_leaves(toolchain()):
        if path == ("firmware", "edk2_commit"):
            continue
        row = record("a")
        _set_leaf(row["build_inputs"]["toolchain"], path, "not-declared")
        with pytest.raises(ValueError, match="toolchain"):
            contract.validate_build_record(row)
    # A GCP firmware names no edk2 identity at all, not even this one.
    for tee_type in ("tdx", "sev-snp"):
        gcp = record("a", tee_type=tee_type, provider="gcp")
        gcp["build_inputs"]["toolchain"]["firmware"].update(
            edk2_tag="edk2-stable202605", edk2_commit="not-declared"
        )
        with pytest.raises(ValueError, match="exactly its class's measurement tool"):
            contract.validate_build_record(gcp)


def test_a_bare_metal_firmware_names_its_edk2_identity():
    for tee_type in ("tdx", "sev-snp"):
        for field in ("edk2_tag", "edk2_commit"):
            row = record("a", tee_type=tee_type)
            del row["build_inputs"]["toolchain"]["firmware"][field]
            with pytest.raises(
                ValueError, match="exactly its class's measurement tool"
            ):
                contract.validate_build_record(row)


@pytest.mark.parametrize(("build_class", "path"), FIELD_CASES, ids=_class_id)
def test_digests_and_commits_of_nothing_are_refused(build_class, path):
    kind = contract.TOOLCHAIN_FIELD_KINDS[path]
    nulls = {
        "digest": ["0" * 64, hashlib.sha256(b"").hexdigest()],
        "commit": ["0" * 40, hashlib.sha1(b"").hexdigest()],  # nosec B324
        "reconstructor_version": [
            "0" * 40,
            hashlib.sha1(b"").hexdigest(),
        ],  # nosec B324
    }.get(kind, [])
    for value in nulls:
        row = record("a", tee_type=build_class[0], provider=build_class[1])
        _set_leaf(row["build_inputs"]["toolchain"], path, value)
        with pytest.raises(ValueError, match="of nothing"):
            contract.validate_build_record(row)


# Values of the wrong shape for each field kind (placeholders are covered above).
WRONG_SHAPES = {
    "digest": ["sha256:" + "a" * 64, "A" * 64, "a" * 63, 7],
    "commit": ["a" * 39, "a" * 64, "A" * 40, "HEAD", "v1.0"],
    "package": ["Qemu", "q", "qemu system", "qemu/x86", 1],
    "package_version": ["v8.2.2", "latest", "1:", "8.2 2", 8],
    "filename": ["../OVMF.fd", "/usr/share/../OVMF.fd", "./OVMF.fd", "OVMF.fd/", "a b"],
    "edk2_tag": ["edk2-stable2026", "stable202605", "edk2-stable202605-rc", "master"],
    "tool_version": ["v0.0.13", "latest", "0.0.13 ", "0..13", ["0.0.13"]],
    "reconstructor_version": ["v1", "1.", "latest", "a" * 39],
}


@pytest.mark.parametrize(("build_class", "path"), FIELD_CASES, ids=_class_id)
def test_each_toolchain_field_refuses_a_value_of_another_shape(build_class, path):
    for value in WRONG_SHAPES.get(contract.TOOLCHAIN_FIELD_KINDS[path], []):
        row = record("a", tee_type=build_class[0], provider=build_class[1])
        _set_leaf(row["build_inputs"]["toolchain"], path, value)
        with pytest.raises(ValueError, match="toolchain"):
            contract.validate_build_record(row)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("qemu", "package_version"), "1:10.2.1+ds-1ubuntu3.2"),
        (("qemu", "package_version"), "8.2.2~rc1"),
        (("firmware", "filename"), "OVMF.fd"),
        (("rootfs_reconstructor_version",), "2d1c988fb84d5112d8bf22c1f96d2332c7c49043"),
        (("rootfs_reconstructor_version",), "1.2"),
        (("tdx_measure_commit",), "b03a21a63e3bd001f52c527e5a57feddb53a690b"),
    ],
)
def test_real_identities_of_each_shape_pass(path, value):
    row = record("a")
    _set_leaf(row["build_inputs"]["toolchain"], path, value)
    contract.validate_build_record(row)
    snp = record("a", tee_type="sev-snp")
    snp["build_inputs"]["toolchain"]["sev_snp_measure"]["version"] = "1.0.0rc2"
    contract.validate_build_record(snp)


def test_atomic_write_has_no_partial_destination(tmp_path, monkeypatch):
    output = tmp_path / "record.json"
    output.write_bytes(b"previous")

    def fail(*args):
        raise OSError("simulated crash before rename")

    monkeypatch.setattr(contract.os, "replace", fail)
    with pytest.raises(OSError):
        contract.atomic_write(output, b"next")
    assert output.read_bytes() == b"previous"
    assert list(tmp_path.iterdir()) == [output]


