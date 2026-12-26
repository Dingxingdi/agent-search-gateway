import io
import json
import os
import subprocess
import sys
import urllib.request
from functools import partial
from pathlib import Path

import pytest

from scripts.release_migration import ledger as journal
from scripts.release_migration.ledger import Access, Fact, Intent, Ledger

BASELINE = "b" * 64
UPLOAD = Intent("target", "pypi", "0.5.0", "v0.5.0", "absent", "a" * 64)


def before(item: Intent) -> Fact:
    return Fact(item.exact_id, item.before)


@pytest.fixture
def ledger(tmp_path: Path) -> Ledger:
    book = Ledger(tmp_path)
    book.pin_rules(BASELINE, before)
    return book


def test_resume_prioritizes_unrestored_rule_over_pending_upload(tmp_path: Path) -> None:
    upload = UPLOAD
    baseline = BASELINE
    calls: list[str] = []
    remote = {"pypi": "absent", "rules": baseline}

    def read(item: Intent) -> Fact:
        calls.append(item.service)
        return Fact(item.exact_id, remote[item.service])

    def send() -> None:
        events = (tmp_path / "events.jsonl").read_text().splitlines()
        assert json.loads(events[-1])["state"] == "intent"
        calls.append("upload")
        remote["pypi"] = upload.expected
        raise TimeoutError

    book = Ledger(tmp_path)
    book.pin_rules(baseline, read)
    assert book.issue(upload, read, send, Access(approved=True)).state == "pending"
    book.mark_window(read)
    remote["rules"] = "c" * 64
    calls.clear()
    restart = Ledger(tmp_path)
    [blocked] = restart.resume(read, record=True)
    assert calls == ["rules"]
    assert blocked.next_step == "restore-or-escalate"

    remote["rules"] = baseline
    calls.clear()
    results = restart.resume(read, record=True)
    assert calls == ["rules", "pypi"]
    assert [item.state for item in results] == ["verified", "verified"]
    assert restart.issue(upload, read, send, Access(approved=True)).state == "verified"
    assert "upload" not in calls
    assert restart.verified(upload)


def test_read_only_account_cannot_write(ledger: Ledger) -> None:
    tag = Intent("target", "git", "v0.5.0", "v0.5.0", "absent", "a" * 64)
    calls: list[str] = []
    event = ledger.issue(tag, before, lambda: calls.append("push"), Access())
    assert not calls and event.next_step == "verify-writer"


def test_upload_waits_for_environment_approval(ledger: Ledger) -> None:
    calls: list[str] = []
    event = ledger.issue(UPLOAD, before, lambda: calls.append("upload"), Access(writer=True))
    assert not calls and event.next_step == "await-approval"


def test_cleanup_requires_owner_even_with_publish_approval(ledger: Ledger) -> None:
    old = Intent("cleanup", "pypi", "7.2.0", "v7.2.0", "a" * 64, "absent")
    calls: list[str] = []
    event = ledger.issue(old, before, lambda: calls.append("delete"), Access(approved=True))
    assert not calls and event.next_step == "verify-owner"


def test_another_writer_cannot_issue_a_request_on_the_same_row(ledger: Ledger) -> None:
    tag = Intent("target", "git", "v0.5.0", "v0.5.0", "absent", "a" * 64)
    calls: list[str] = []

    def send() -> None:
        second = Ledger(ledger.path.parent)
        try:
            second.issue(tag, before, lambda: calls.append("push"), Access(writer=True))
        except BlockingIOError:
            calls.append("busy")

    ledger.issue(UPLOAD, before, send, Access(approved=True))
    assert calls == ["busy"]


def test_truncation_before_final_newline_stops_reconciliation(ledger: Ledger) -> None:
    ledger.path.write_bytes(ledger.path.read_bytes()[:-1])
    reads: list[str] = []
    with pytest.raises(ValueError, match="truncated"):
        ledger.resume(lambda item: reads.append(item.service))
    assert not reads


def test_timed_out_restoration_requires_authoritative_readback(ledger: Ledger) -> None:
    ledger.mark_window(before)

    def unavailable(item: Intent) -> Fact:
        raise TimeoutError

    [result] = ledger.resume(unavailable, record=True)
    assert result.state == "pending" and result.next_step == "restore-or-escalate"
    calls: list[str] = []
    with pytest.raises(ValueError, match="protection"):
        ledger.issue(UPLOAD, before, lambda: calls.append("send"), Access(approved=True))
    assert not calls
    assert ledger.resume(before, record=True)[0].state == "verified"


def test_signed_url_markers_never_reach_journal_or_result(ledger: Ledger) -> None:
    marker = "https://example.invalid/packages?signature=sample-secret"

    def untrusted(item: Intent) -> Fact:
        if item.service != "rules" and item.before == "absent":
            return Fact(item.exact_id, marker)
        return before(item)

    ledger.issue(UPLOAD, before, lambda: None, Access(approved=True))
    statuses = ledger.resume(untrusted, record=True)
    assert marker not in str(statuses) + ledger.path.read_text()
    assert statuses[1].state == "pending"


def test_resume_cli_is_read_only_in_new_migration_directory(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "scripts.release_migration", "resume", "--root", str(tmp_path)],
        capture_output=True,
        text=True,
    )
    assert result.stdout, "first action must be an explicit protection check"
    [first] = json.loads(result.stdout)
    assert result.returncode == 0 and not list(tmp_path.iterdir())
    assert set(first) == {"phase", "object", "state", "at", "next_step"}
    assert first["state"] == "not-started" and first["next_step"] == "verify-effective-rules"


def test_resume_cli_rechecks_effective_rules_without_writing(
    ledger: Ledger, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from scripts.release_migration.__main__ import main

    ledger.mark_window(before)
    original = ledger.path.read_bytes()
    calls: list[list[str]] = []

    def gh(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, "[[]]")

    monkeypatch.setattr(subprocess, "run", gh)
    assert main(["resume", "--root", str(ledger.path.parent)]) == 1
    [first] = json.loads(capsys.readouterr().out)
    assert calls and "rulesets" in " ".join(calls[0])
    assert first["next_step"] == "restore-or-escalate"
    assert ledger.path.read_bytes() == original


def test_live_git_reads_annotated_tag_and_peeled_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    tag = "v0.5.0"
    oid, commit = "1" * 40, "2" * 40
    wanted = journal.fingerprint([oid, commit])
    item = Intent("target", "git", tag, tag, "absent", wanted)
    refs = [{"ref": f"refs/tags/{tag}", "object": {"type": "tag", "sha": oid}}]
    meta = {"tag": tag, "sha": oid, "object": {"type": "commit", "sha": commit}}
    responses = {f"git/matching-refs/tags/{tag}": refs, f"git/tags/{oid}": meta}
    monkeypatch.setattr(journal, "github", responses.__getitem__)
    assert journal.read_live(item) == Fact(tag, wanted)
    refs[0]["ref"] = f"refs/tags/{tag}-other"
    assert journal.read_live(item) == Fact(tag, "absent")


def test_live_release_recreation_and_run_are_bound_to_exact_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = {
        "id": 87,
        "event": "workflow_dispatch",
        "head_sha": "a" * 40,
        "path": ".github/workflows/release.yml",
        "run_attempt": 1,
        "status": "completed",
        "conclusion": "success",
    }

    def gh(path: str, *, paginated: bool = False) -> object:
        if paginated:
            return [{"id": 42, "tag_name": "v7.2.0"}]
        if path == "actions/runs/87":
            return run
        return {"permissions": {"push": True}}

    monkeypatch.setattr(journal, "github", gh)
    old = Intent("cleanup", "release", "41", "v7.2.0", BASELINE, "absent")
    assert journal.check(old, journal.read_live, None).state == "conflict"
    action = Intent("target", "run", "87", "v0.5.0", "absent", journal.fingerprint(run))
    assert journal.read_live(action) == Fact("87", action.expected)


def test_live_pypi_rechecks_files_and_never_counts_yanked_as_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = {
        "filename": "agent_search_gateway-0.5.0.tar.gz",
        "size": 10,
        "digests": {"sha256": BASELINE},
        "yanked": False,
    }
    versions = {"0.5.0": [record]}

    def fetch(url: str, *, timeout: int) -> io.BytesIO:
        assert url == "https://pypi.org/pypi/agent-search-gateway/json"
        info = {"name": "agent-search-gateway"}
        return io.BytesIO(json.dumps({"info": info, "releases": versions}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fetch)
    digest = journal.fingerprint([[record["filename"], 10, BASELINE, False]])
    assert journal.read_live(UPLOAD) == Fact(UPLOAD.exact_id, digest)
    record["yanked"] = True
    assert journal.read_live(UPLOAD) not in {None, Fact("0.5.0", "absent"), Fact("0.5.0", digest)}
    versions.clear()
    assert journal.read_live(UPLOAD) is None


def test_modified_journal_cannot_supply_completion_without_intent(ledger: Ledger) -> None:
    record = json.loads(ledger.path.read_text())
    record["intent"] = vars(UPLOAD)
    record["observed"] = UPLOAD.expected
    with ledger.path.open("a") as stream:
        stream.write(json.dumps(record) + "\n")
    with pytest.raises(ValueError, match="intent"):
        ledger.verified(UPLOAD)


def test_pending_row_isolated_from_another_version(ledger: Ledger) -> None:
    ledger.issue(UPLOAD, before, lambda: None, Access(approved=True))
    calls: list[str] = []
    for name in ("v0.5.0", "v0.6.0"):
        item = Intent("target", "git", name, name, "absent", BASELINE)
        ledger.issue(item, before, partial(calls.append, name), Access(writer=True))
    assert calls == ["v0.6.0"]


def test_no_request_on_fsync_failure(ledger: Ledger, monkeypatch: pytest.MonkeyPatch) -> None:
    def full_disk(handle: int) -> None:
        raise OSError("full")

    monkeypatch.setattr(os, "fsync", full_disk)
    calls: list[str] = []
    with pytest.raises(OSError, match="full"):
        ledger.issue(UPLOAD, before, lambda: calls.append("upload"), Access(approved=True))
    assert not calls


def test_missing_without_prior_deletion_or_changed_id_is_a_conflict(ledger: Ledger) -> None:
    old = Intent("cleanup", "release", "41", "v7.2.0", BASELINE, "absent")
    calls: list[str] = []
    for response in (Fact("41", "absent"), Fact("42", BASELINE), Fact("41", "d" * 64)):

        def read(item: Intent, fact: Fact = response) -> Fact:
            return before(item) if item.service == "rules" else fact

        result = ledger.issue(
            old, read, lambda: calls.append("delete"), Access(writer=True, owner=True)
        )
        assert result.state == "conflict"
    assert not calls


def test_cannot_inject_signed_links_in_object_or_fingerprint(ledger: Ledger) -> None:
    bad = "https://example.invalid/path?signature=sample-secret"
    with pytest.raises(ValueError):
        Intent("target", "run", bad, "v0.5.0", "absent", BASELINE)
    with pytest.raises(ValueError):
        Intent("target", "run", "123", "v0.5.0", "absent", bad)
    assert bad not in ledger.path.read_text()


def test_ambiguous_request_error_never_leaks_or_automatically_replays(ledger: Ledger) -> None:
    sent: list[str] = []

    def send() -> None:
        sent.append("upload")
        raise OSError("signed-marker")

    event = ledger.issue(UPLOAD, before, send, Access(approved=True))
    assert event.state == "pending"
    assert "signed-marker" not in ledger.path.read_text()
    assert ledger.issue(UPLOAD, before, send, Access(approved=True)).state == "pending"
    assert sent == ["upload"]
