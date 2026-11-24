"""The committed builder-key registry verifies the build records of every declared lock.

``builder-keys.json`` holds the public keys that signed the records in the SEV-SNP firmware locks
and the kernel locks. Each lock's two records must verify under two distinct keys of it, over the
lock's inputs, and name the lock's declared output.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "guest-tools/scripts"))
import reproduction_contract as contract  # noqa: E402
from builder_keys_testkit import cosign_environment  # noqa: E402

REGISTRY = ROOT / "builder-keys.json"
DECLARED_LOCKS = [
    ("firmware", "firmware/reproduction-lock.amdsev-checked-cpu.json", "variant"),
    ("firmware", "firmware/reproduction-lock.amdsev-checked-gpu.json", "variant"),
    ("kernel", "guest-tools/build-inputs/kernel-7.0.0-30.30.json", "line"),
    ("kernel", "guest-tools/build-inputs/kernel-hwe-7.0.0-28.28.json", "line"),
]


def test_the_registry_is_canonical_and_lists_two_p256_keys():
    keys = contract.load_builder_keys(REGISTRY)
    assert len(keys) == 2
    document = json.loads(REGISTRY.read_bytes())
    assert document["schema"] == contract.BUILDER_KEYS_SCHEMA
    assert "PRIVATE" not in REGISTRY.read_text(encoding="ascii")


@pytest.mark.parametrize(("artifact", "path", "field"), DECLARED_LOCKS)
def test_every_declared_lock_verifies_under_the_committed_registry(artifact, path, field):
    keys = contract.load_builder_keys(REGISTRY)
    lock = json.loads((ROOT / path).read_bytes())
    assert lock["status"] == "declared"
    assert {record["builder_public_key_sha256"] for record in lock["records"]} == set(keys)
    with patch.dict(os.environ, cosign_environment(), clear=True):
        output = contract.verify_artifact_declaration(
            lock,
            lock["records"],
            artifact=artifact,
            builder_keys=keys,
            subject={field: lock[field]},
        )
    assert output == lock["expected_sha256"]


def test_a_changed_record_does_not_verify_under_the_committed_registry():
    keys = contract.load_builder_keys(REGISTRY)
    lock = json.loads((ROOT / DECLARED_LOCKS[0][1]).read_bytes())
    records = [dict(record) for record in lock["records"]]
    other = "0" * 63 + "1"
    for record in records:
        record["output_sha256"] = other
    with (
        patch.dict(os.environ, cosign_environment(), clear=True),
        pytest.raises(ValueError, match="does not verify under its registry key"),
    ):
        contract.verify_artifact_declaration(
            lock, records, artifact="firmware", builder_keys=keys
        )
