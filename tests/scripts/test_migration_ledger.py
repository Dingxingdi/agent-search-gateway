import json
import os
import subprocess
import sys
from email.message import Message
from functools import partial
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts import verify_pypi_distributions as verifier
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


def project_response(versions: object) -> Mock:
    info = {"name": verifier.NAME, "version": "0.5.0"}
    body = json.dumps({"info": info, "releases": versions}).encode()
    headers = Message()
    headers["Content-Type"] = "application/json"
    headers["Content-Length"] = str(len(body))
    reply = Mock(status=200, headers=headers, length=0, chunked=False)
    reply.read.return_value = body
    return reply


FILE = {
    "filename": "agent_search_gateway-0.5.0.tar.gz",
    "size": 10,
    "digests": {"sha256": BASELINE},
    "yanked": False,
}


def test_live_pypi_rechecks_files_and_never_counts_yanked_as_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = FILE.copy()
    versions = {"0.5.0": [record]}

    connect = Mock()
    conn = connect.return_value
    conn.getresponse.return_value.__enter__ = Mock(side_effect=lambda: project_response(versions))
    conn.getresponse.return_value.__exit__ = Mock(return_value=False)
    monkeypatch.setattr("http.client.HTTPSConnection", connect)
    digest = journal.fingerprint([[record["filename"], 10, BASELINE, False]])
    assert journal.read_live(UPLOAD) == Fact(UPLOAD.exact_id, digest)
    connect.assert_called_once_with("pypi.org", timeout=10)
    conn.request.assert_called_once_with("GET", "/pypi/agent-search-gateway/json")
    record["yanked"] = True
    assert journal.read_live(UPLOAD) not in {None, Fact("0.5.0", "absent"), Fact("0.5.0", digest)}
    versions.clear()
    assert journal.read_live(UPLOAD) is None


@pytest.mark.parametrize(
    "damage", ["partial", "redirect", "truncated", "range", "link", "empty", "missing", "stale"]
)
def test_incomplete_index_cannot_complete_deletion(
    ledger: Ledger, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    old = Intent("cleanup", "pypi", "7.2.0", "v7.2.0", BASELINE, "absent")
    ledger.issue(old, before, lambda: None, Access(owner=True))
    reply = project_response({"0.5.0": [FILE]})
    if damage == "partial":
        reply.status = 206
    elif damage == "redirect":
        reply.status = 302
        reply.headers["Location"] = "https://example.invalid/"
    elif damage == "truncated":
        reply.length = 10
    elif damage == "range":
        reply.headers["Content-Range"] = "bytes 0-50/100"
    elif damage == "link":
        reply.headers["Link"] = "next"
    elif damage == "empty":
        reply = project_response({"0.5.0": []})
    elif damage == "missing":
        reply = project_response({"0.5.0": [{}]})
    connect = Mock()
    conn = connect.return_value
    conn.getresponse.return_value.__enter__ = Mock(side_effect=lambda: reply)
    conn.getresponse.return_value.__exit__ = Mock(return_value=False)
    monkeypatch.setattr("http.client.HTTPSConnection", connect)
    monkeypatch.setattr(verifier, "fetch_index", lambda v: {} if damage == "stale" else None)

    def read(item: Intent) -> Fact | None:
        return before(item) if item.service == "rules" else journal.read_live(item)

    assert ledger.resume(read, record=True)[1].state == "pending"
    assert not ledger.verified(old)
    reply = project_response({"0.5.0": [FILE]})
    monkeypatch.setattr(verifier, "fetch_index", lambda v: None)
    assert ledger.resume(read, record=True)[1].state == "verified"
    assert ledger.verified(old)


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


WHEEL, SDIST = verifier._filenames("0.5.0")
DIGESTS = {WHEEL: "a" * 64, SDIST: BASELINE}
SIZES = {WHEEL: 12, SDIST: 10}
TAG = "v0.5.0"
OID, COMMIT = "1" * 40, "2" * 40
ACCESS = Access(writer=True, approved=True)


class Publishing:
    """Local endpoints for a known release with independently observed upload progress."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.release = {
            "id": 41,
            "tag_name": TAG,
            "name": TAG,
            "body": "notes",
            "draft": False,
            "prerelease": False,
            "published_at": "2026-01-01T00:00:00Z",
        }
        self.assets: list[dict[str, object]] = []
        self.files: list[dict[str, object]] = []
        self.commit = COMMIT
        self.idle: bool | None = True
        self.requests: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
        monkeypatch.setattr(journal, "github", self.get)
        monkeypatch.setattr(journal, "rules_fingerprint", lambda: BASELINE)
        monkeypatch.setattr(
            verifier,
            "fetch_index",
            lambda version: (
                {str(f["filename"]): DIGESTS[str(f["filename"])] for f in self.files}
                if self.files
                else None
            ),
        )
        monkeypatch.setattr(journal, "pypi_releases", self.index)

    def get(self, path: str, *, paginated: bool = False) -> object:
        if path == "releases/41/assets?per_page=100" and paginated:
            return self.assets
        if paginated:
            return [{**self.release, "assets": self.assets}]
        if path == "git/matching-refs/tags/" + TAG:
            return [{"ref": f"refs/tags/{TAG}", "object": {"type": "tag", "sha": OID}}]
        if path == "git/tags/" + OID:
            return {"tag": TAG, "sha": OID, "object": {"type": "commit", "sha": self.commit}}
        assert path == ""
        return {"full_name": journal.REPOSITORY, "permissions": {"push": True}}

    def index(self) -> dict[str, list[dict[str, object]]]:
        return {"0.5.0": self.files} if self.files else {}

    def send(self, github: tuple[str, ...], pypi: tuple[str, ...]) -> None:
        self.requests.append((github, pypi))
        for name in github:
            self.assets.append(
                {
                    "id": len(self.assets) + 1,
                    "name": name,
                    "size": SIZES[name],
                    "digest": "sha256:" + DIGESTS[name],
                    "state": "uploaded",
                }
            )
        for name in pypi:
            self.files.append(
                {
                    "filename": name,
                    "size": SIZES[name],
                    "digests": {"sha256": DIGESTS[name]},
                    "yanked": False,
                }
            )


def test_partial_delivery_rechecks_both_sides_before_supplementing(
    ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = Publishing(monkeypatch)
    delivery = journal.Delivery(
        journal.fingerprint([OID, COMMIT]), journal.fingerprint(service.release), DIGESTS, SIZES
    )
    item = delivery.intent("target", TAG, "41")

    def lost_response(github: tuple[str, ...], pypi: tuple[str, ...]) -> None:
        assert set(github) == set(pypi) == {WHEEL, SDIST}
        service.send((WHEEL,), (SDIST,))
        raise TimeoutError

    def idle(tag: str) -> bool | None:
        assert tag == TAG
        return service.idle

    assert (
        ledger.deliver(item, journal.read_live, lost_response, ACCESS, idle=idle).state == "pending"
    )
    assert len(service.requests) == 1
    restart = Ledger(ledger.path.parent)
    assert restart.resume(journal.read_live, record=True)[1].state == "pending"
    assert len(service.requests) == 1

    def supplement(github: tuple[str, ...], pypi: tuple[str, ...]) -> None:
        audit = json.loads(ledger.path.read_text().splitlines()[-1])
        assert audit["state"] == "supplement"
        assert audit["assets"] == {WHEEL: 1}
        assert audit["indexed"] == [SDIST]
        service.send(github, pypi)

    assert (
        restart.deliver(item, journal.read_live, supplement, ACCESS, idle=idle).state == "verified"
    )
    assert restart.verified(item)
    assert (
        restart.deliver(item, journal.read_live, supplement, ACCESS, idle=idle).state == "verified"
    )
    assert service.requests == [((WHEEL,), (SDIST,)), ((SDIST,), (WHEEL,))]
    assert service.assets[0]["id"] == 1


@pytest.mark.parametrize(
    "damage",
    [
        "busy",
        "unknown",
        "timeout",
        "readonly",
        "unapproved",
        "commit",
        "id",
        "notes",
        "draft",
        "asset-id",
        "asset-digest",
        "asset-size",
        "unexpected",
        "yanked",
        "index-size",
        "index-stale",
        "pypi-gone",
        "github-gone",
    ],
)
def test_unsafe_supplement_never_writes(
    ledger: Ledger, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    service = Publishing(monkeypatch)
    plan = journal.Delivery(
        journal.fingerprint([OID, COMMIT]), journal.fingerprint(service.release), DIGESTS, SIZES
    )
    item = plan.intent("target", TAG, "41")

    def partial_upload(github: tuple[str, ...], pypi: tuple[str, ...]) -> None:
        service.send((WHEEL,), (SDIST,))

    def idle(tag: str) -> bool | None:
        if damage == "timeout":
            raise TimeoutError
        return service.idle

    first = ledger.deliver(item, journal.read_live, partial_upload, ACCESS, idle=lambda tag: True)
    assert first.state == "pending"
    access = ACCESS
    if damage == "busy":
        service.idle = False
    elif damage == "unknown":
        service.idle = None
    elif damage == "readonly":
        access = Access(approved=True)
    elif damage == "unapproved":
        access = Access(writer=True)
    elif damage == "commit":
        service.commit = "3" * 40
    elif damage == "id":
        service.release["id"] = 42
    elif damage == "notes":
        service.release["body"] = "different"
    elif damage == "draft":
        service.release["draft"] = True
    elif damage == "asset-id":
        service.assets[0]["id"] = 99
    elif damage == "asset-digest":
        service.assets[0]["digest"] = "sha256:" + BASELINE
    elif damage == "asset-size":
        service.assets[0]["size"] = 3
    elif damage == "unexpected":
        service.assets[0]["name"] = "new.txt"
    elif damage == "yanked":
        service.files[0]["yanked"] = True
    elif damage == "index-size":
        service.files[0]["size"] = 20
    elif damage == "index-stale":
        monkeypatch.setattr(verifier, "fetch_index", lambda version: None)
    elif damage == "pypi-gone":
        service.files.clear()
    elif damage == "github-gone":
        service.assets.clear()
    status = ledger.deliver(item, journal.read_live, service.send, access, idle=idle)
    assert status.state in ("pending", "conflict")
    assert len(service.requests) == 1
    assert not ledger.verified(item)
    assert "supplement" not in ledger.path.read_text()


@pytest.mark.parametrize("swap", [False, True])
def test_original_github_pair_is_preserved_when_only_pypi_is_missing(
    ledger: Ledger, monkeypatch: pytest.MonkeyPatch, swap: bool
) -> None:
    service = Publishing(monkeypatch)
    service.send((WHEEL, SDIST), (WHEEL,))
    plan = journal.Delivery(
        journal.fingerprint([OID, COMMIT]),
        journal.fingerprint(service.release),
        DIGESTS,
        SIZES,
        {WHEEL: 1, SDIST: 2},
        [WHEEL],
    )
    item = plan.intent("target", TAG, "41")

    def finish(github: tuple[str, ...], pypi: tuple[str, ...]) -> None:
        service.send(github, pypi)
        if swap:
            service.assets[0]["id"] = 321

    status = ledger.deliver(
        item, journal.read_live, finish, Access(approved=True), idle=lambda tag: True
    )
    assert status.state == ("conflict" if swap else "verified")
    assert ledger.verified(item) is not swap
    assert service.requests[-1] == ((), (SDIST,))


def test_cleanup_cannot_be_recast_as_a_supplement(
    ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = Publishing(monkeypatch)
    plan = journal.Delivery(
        journal.fingerprint([OID, COMMIT]), journal.fingerprint(service.release), DIGESTS, SIZES
    )
    with pytest.raises(ValueError):
        plan.intent("cleanup", TAG, "41")
    item = plan.intent("target", TAG, "41")
    with pytest.raises(ValueError):
        ledger.issue(item, journal.read_live, lambda: service.send((), ()), ACCESS)
    old = Intent("cleanup", "release", "41", TAG, BASELINE, "absent")
    with pytest.raises(ValueError):
        ledger.deliver(old, journal.read_live, service.send, ACCESS, idle=lambda tag: True)
    assert not service.requests


def test_run_finishing_during_reconciliation_cannot_trigger_a_duplicate(
    ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = Publishing(monkeypatch)
    plan = journal.Delivery(
        journal.fingerprint([OID, COMMIT]), journal.fingerprint(service.release), DIGESTS, SIZES
    )
    item = plan.intent("target", TAG, "41")

    def partial_send(github: tuple[str, ...], pypi: tuple[str, ...]) -> None:
        service.send((WHEEL,), (SDIST,))
        raise TimeoutError

    def run_finished(tag: str) -> bool:
        if len(service.assets) == 1:
            service.send((SDIST,), (WHEEL,))
        return True

    ledger.deliver(item, journal.read_live, partial_send, ACCESS, idle=lambda tag: True)
    result = ledger.deliver(item, journal.read_live, service.send, ACCESS, idle=run_finished)
    assert len(service.requests) == 2
    assert result.state == "verified"


def test_truncated_github_inventory_blocks_delivery(
    ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = Publishing(monkeypatch)
    service.send((WHEEL,), ())
    plan = journal.Delivery(
        journal.fingerprint([OID, COMMIT]), journal.fingerprint(service.release), DIGESTS, SIZES
    )
    item = plan.intent("target", TAG, "41")

    def stale(path: str, *, paginated: bool = False) -> object:
        if path == "releases?per_page=100":
            return [{**service.release, "assets": []}]
        return service.get(path, paginated=paginated)

    monkeypatch.setattr(journal, "github", stale)
    result = ledger.deliver(item, journal.read_live, service.send, ACCESS, idle=lambda tag: True)
    assert len(service.requests) == 1
    assert result.state == "pending"


def test_complete_delivery_only_rechecks_original_identities(
    ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = Publishing(monkeypatch)
    service.send((WHEEL, SDIST), (SDIST, WHEEL))
    plan = journal.Delivery(
        journal.fingerprint([OID, COMMIT]),
        journal.fingerprint(service.release),
        DIGESTS,
        SIZES,
        {WHEEL: 1, SDIST: 2},
        [SDIST, WHEEL],
    )
    item = plan.intent("target", TAG, "41")
    status = ledger.deliver(item, journal.read_live, service.send, Access(), idle=lambda tag: True)
    assert status.state == "verified"
    assert len(service.requests) == 1
    assert len(ledger.path.read_text().splitlines()) == 1
