"""The first published pair was signed by a manual repair of the release workflow."""

import base64
import json
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from scripts.release_migration import manifest, preparation
from scripts.release_migration.ledger import REPOSITORY

FIRST = manifest.load_manifest()[0]
SIGNER = "f650a4599568f274b081a3f298df79d097e05b7e"
RUN = "33609939987"
CONTROL = "c" * 40
FILES = [
    {
        "filename": "agent_search_gateway-0.1.0-py3-none-any.whl",
        "sha256": "22d2212d3a163b4ed3688820d8e66eea67a327abb9e7b17eb0108877bece9afa",
    },
    {
        "filename": "agent_search_gateway-0.1.0.tar.gz",
        "sha256": "8ef75fcbebcf5c9e73a07189c3aafedde4a67fa60804a228cb88d3c3c13220db",
    },
]
ORIGIN = {
    "run_id": RUN,
    "release_id": 381093489,
    "asset_ids": {FILES[0]["filename"]: 540880193, FILES[1]["filename"]: 540880182},
    "release_sha256": "9ef0b1e2e115558bb718cddeec129233de2e60a0e78872c9d8884a6f2de10db6",
    "proofs_sha256": "80f7682f67cddaadc777247d28447756423fe7108249ea6d12ca5f98b1ebbc8c",
}


def proofs(run: str = RUN, attempt: str = "1") -> dict[str, Any]:
    invocation = f"https://github.com/{REPOSITORY}/actions/runs/{run}/attempts/{attempt}"
    statement = {
        "subject": [{"name": f["filename"], "digest": {"sha256": f["sha256"]}} for f in FILES],
        "predicate": {"runDetails": {"metadata": {"invocationId": invocation}}},
    }
    bundle = {
        "dsseEnvelope": {
            "payload": base64.b64encode(json.dumps(statement).encode()).decode(),
            "payloadType": "application/vnd.in-toto+json",
            "signatures": [{"sig": "YQ=="}],
        },
        "verificationMaterial": {"certificate": {"rawBytes": "YQ=="}},
    }
    return {f["sha256"]: [bundle] for f in FILES}


def test_first_release_checks_both_signatures_at_the_exact_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    verified = []

    def verify(command: list[str], **kwargs: Any) -> None:
        assert command[:3] == ["gh", "attestation", "verify"]
        assert kwargs["check"] and "--deny-self-hosted-runners" in command
        assert command[command.index("--source-ref") + 1] == "refs/heads/main"
        assert command[command.index("--signer-workflow") + 1] == (
            f"{REPOSITORY}/.github/workflows/release.yml"
        )
        for flag in ("--source-digest", "--signer-digest"):
            assert command[command.index(flag) + 1] == SIGNER
        verified.append(Path(command[3]).name)

    monkeypatch.setattr(subprocess, "run", verify)
    assert preparation._verify_signatures(tmp_path, FILES, proofs(), FIRST, CONTROL, "17") == RUN
    assert verified == [f["filename"] for f in FILES]
    result = manifest.preparation_manifest(FIRST, "17", CONTROL, FILES, ORIGIN, "9", "a" * 64)
    assert result["workflow_sha"] == SIGNER
    assert result["build_commit"] == "8d03e3894049fa7c392f999d6345db534d5c8a36"
    assert result["control_sha"] == CONTROL
    assert result["proof_run_id"] == RUN


@pytest.mark.parametrize(("run", "attempt"), [("17", "1"), (RUN, "2")])
def test_first_release_rejects_other_invocations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run: str, attempt: str
) -> None:
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected verifier"))
    with pytest.raises(ValueError):
        preparation._verify_signatures(tmp_path, FILES, proofs(run, attempt), FIRST, CONTROL, "17")


@pytest.mark.parametrize(
    ("row", "files", "origin"),
    [
        (replace(FIRST, target_oid="a" * 40), FILES, ORIGIN),
        (replace(FIRST, source_commit="a" * 40), FILES, ORIGIN),
        (replace(FIRST, mode="rebuild"), FILES, ORIGIN),
        (FIRST, [dict(FILES[0], sha256="a" * 64), FILES[1]], ORIGIN),
        (FIRST, FILES[:1], ORIGIN),
        (FIRST, FILES, dict(ORIGIN, run_id="17")),
        (FIRST, FILES, dict(ORIGIN, release_id=42)),
        (FIRST, FILES, dict(ORIGIN, asset_ids={})),
        (FIRST, FILES, dict(ORIGIN, proofs_sha256="a" * 64)),
        (FIRST, FILES, dict(ORIGIN, release_sha256="a" * 64)),
    ],
)
def test_first_release_rejects_other_sources(
    row: manifest.Row, files: list[dict[str, str]], origin: dict[str, Any]
) -> None:
    with pytest.raises(ValueError):
        manifest.preparation_manifest(row, "17", CONTROL, files, origin, "9", "a" * 64)
