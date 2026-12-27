"""Administrator and independent recovery service share only a simulated rule store."""

from __future__ import annotations

import json
import multiprocessing
import os
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

from scripts.release_migration import cleanup, ledger, manifest, protection, snapshot
from scripts.release_migration.ledger import Event, Ledger, fingerprint
from scripts.release_migration.snapshot import Record
from tests.scripts import test_migration_cleanup as gate

ROLE = 26
TAG = "refs/tags/v12.0.0"


def rules() -> list[Record]:
    def rule(number: int, operations: list[str], include: list[str]) -> Record:
        return dict(
            id=number,
            source_type="Repository",
            source=ledger.REPOSITORY,
            target="tag",
            enforcement="active",
            conditions=dict(ref_name=dict(include=include, exclude=[])),
            rules=[dict(type=operation) for operation in operations],
            bypass_actors=[],
        )

    inherited = rule(1, ["creation", "update"], ["~ALL"])
    inherited.update(source_type="Organization", source="Dingxingdi")
    inherited["bypass_actors"] = [dict(actor_type="Team", actor_id=7, bypass_mode="always")]
    main = rule(2, ["deletion", "pull_request"], ["~DEFAULT_BRANCH"])
    main.update(target="branch")
    return [inherited, main, rule(3, ["deletion"], [TAG])]


@dataclass
class Admin:
    root: Path
    fault: str = ""

    def event(self, name: str) -> None:
        with (self.root / "calls").open("a") as log:
            print(name, file=log)

    def calls(self) -> list[str]:
        return (self.root / "calls").read_text().splitlines()

    def write(self, state: list[Record]) -> None:
        (self.root / "state").write_text(json.dumps(state))

    def inspect(self) -> protection.Snapshot:
        if self.fault == "inaccessible":
            raise PermissionError("sensitive detail")
        state = json.loads((self.root / "state").read_text())
        if self.fault == "unversioned" and state != rules():
            return protection.Snapshot(state, ROLE, "")
        if self.fault == "readback" and state != rules():
            raise TimeoutError("sensitive detail")
        if self.fault == "drift":
            self.fault = ""
            return protection.Snapshot(state, ROLE, "obsolete")
        if self.fault == "role":
            return protection.Snapshot(state, ROLE + 1, "version-1")
        return protection.Snapshot(state, ROLE, "version-1")

    def ready(self, change: protection.Change) -> bool:
        return self.fault != "no-revoke" and change.original.digest() == self.inspect().digest()

    def grant(self, change: protection.Change) -> None:
        assert Ledger(self.root)._latest()[("protection", "rules", "repository")].state == "intent"
        self.event("grant")
        actual = change.effective()
        if self.fault == "update":
            actual[0]["conditions"]["ref_name"]["exclude"] = [TAG]
        self.write(actual)
        if self.fault == "grant":
            raise TimeoutError("sensitive detail")

    def revoke(self, change: protection.Change) -> None:
        if self.fault == "crash":
            os._exit(74)
        self.event("restore")
        if self.fault == "not-applied":
            self.fault = ""
            raise TimeoutError("private detail")
        state = self.inspect().rules
        for rule in state:
            if rule["id"] in change.ids:
                rule["bypass_actors"].remove(change.actor)
        self.write(state)
        if self.fault == "lost-reply":
            raise TimeoutError("private detail")


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[gate.Services, Admin]:
    admin = Admin(tmp_path)
    admin.write(rules())
    monkeypatch.setattr(gate, "RULES", fingerprint({r["id"]: r for r in rules()}))
    service = gate.Services(tmp_path, monkeypatch)
    journal = Ledger(tmp_path)
    for row in service.rows[6:]:
        items = snapshot.cleanup_intents(row, service.originals[row.source_tag])
        for key in ["release", "git"] if row != service.rows[-1] else ["release"]:
            item = items[key]
            journal._append(Event(item, "intent", "read-back", item.before))
            if key == "release":
                service.remove(item.exact_id)
            else:
                service.tags.pop(item.tag)
            journal._append(Event(item, "verified", "continue-verification", "absent"))
    return service, admin


def test_effective_delta_only_allows_admin_delete_on_remaining_tags(
    setup: tuple[gate.Services, Admin],
) -> None:
    service, admin = setup
    admin.fault = "update"
    with (
        pytest.raises(cleanup.Blocked, match="restore"),
        cleanup.tag_window(service.repo, admin, Admin(service.repo), remote=service),
    ):
        admin.event("delete")
    assert admin.calls() == ["grant", "restore"]
    assert admin.inspect().rules[-1]["bypass_actors"] == []
    event = Ledger(service.repo)._latest()[("protection", "rules", "repository")]
    assert event.state == "intent" and event.next_step == "restore-or-escalate"
    (directory,) = (service.repo / "rules").iterdir()
    observed = snapshot._read(directory / "effective.json")
    assert observed["rules"][0]["conditions"]["ref_name"]["exclude"] == [TAG]


@pytest.mark.parametrize(
    "extra",
    ["v12.0.00", "v0.1.0", "v0.28.0", "v11.2.0", "v12.*", "*"],
)
def test_additional_name_cannot_share_the_exception(extra: str) -> None:
    original = rules()
    original[-1]["conditions"]["ref_name"]["include"].append("refs/tags/" + extra)
    with pytest.raises(ValueError):
        protection._rules(protection.Snapshot(original, ROLE, "v1"), [TAG])


@pytest.mark.parametrize(
    "fault",
    [
        "global",
        "bypass",
        "disabled",
        "excluded",
        "inherited",
        "overlap",
        "creation",
        "update",
        "missing-update",
        "missing-creation",
        "role",
    ],
)
def test_only_dedicated_active_rules_with_no_other_delete_blocker(fault: str) -> None:
    original = rules()
    deletion = original[-1]
    if fault == "global":
        deletion["conditions"]["ref_name"]["include"] = ["~ALL"]
    elif fault == "bypass":
        deletion["bypass_actors"] = original[0]["bypass_actors"]
    elif fault == "disabled":
        deletion["enforcement"] = "disabled"
    elif fault == "excluded":
        deletion["conditions"]["ref_name"]["exclude"] = [TAG]
    elif fault == "inherited":
        deletion.update(source_type="Organization", source="Dingxingdi")
    elif fault == "overlap":
        original[0]["rules"].append(dict(type="deletion"))
    elif fault in ("creation", "update"):
        deletion["rules"].append(dict(type=fault))
    elif fault.startswith("missing-"):
        original[0]["rules"].remove(dict(type=fault.removeprefix("missing-")))
    with pytest.raises(ValueError):
        protection._rules(
            protection.Snapshot(original, 0 if fault == "role" else ROLE, "v1"), [TAG]
        )


def test_read_only_identity_cannot_request_a_grant(setup: tuple[gate.Services, Admin]) -> None:
    service, admin = setup
    service.admin = False
    with (
        pytest.raises(cleanup.Blocked, match="admin"),
        cleanup.tag_window(service.repo, admin, Admin(service.repo), remote=service),
    ):
        pytest.fail("unexpected exception")
    assert not (service.repo / "calls").exists()


@pytest.mark.parametrize("fault", ["grant", "readback", "unversioned"])
def test_unknown_grant_is_restored_first(setup: tuple[gate.Services, Admin], fault: str) -> None:
    service, admin = setup
    admin.fault = fault
    with (
        pytest.raises(cleanup.Blocked, match="restore"),
        cleanup.tag_window(service.repo, admin, Admin(service.repo), remote=service),
    ):
        admin.event("delete")
    assert admin.calls() == ["grant", "restore"]
    assert admin.inspect().rules == rules()


@pytest.mark.parametrize("fault", ["inaccessible", "no-revoke"])
def test_recovery_access_failure_prevents_every_write(
    setup: tuple[gate.Services, Admin], fault: str
) -> None:
    service, admin = setup
    with (
        pytest.raises(cleanup.Blocked),
        cleanup.tag_window(service.repo, admin, Admin(service.repo, fault), remote=service),
    ):
        pytest.fail("unexpected exception")
    assert not (service.repo / "calls").exists()


@pytest.mark.parametrize("fault", ["role", "drift"])
def test_two_independent_fresh_reads_are_required(
    setup: tuple[gate.Services, Admin], fault: str
) -> None:
    service, admin = setup
    admin.fault = fault
    with (
        pytest.raises(cleanup.Blocked),
        cleanup.tag_window(service.repo, admin, Admin(service.repo), remote=service),
    ):
        pytest.fail("unexpected exception")
    assert not (service.repo / "calls").exists()


def test_disjoint_wildcards_do_not_hide_or_expand_the_scope() -> None:
    original = rules()
    original[0]["conditions"]["ref_name"]["include"] = ["refs/tags/v*.*.*"]
    inherited = dict(original[0], id=4, rules=[dict(type="deletion")])
    inherited["conditions"] = dict(ref_name=dict(include=["~ALL"], exclude=[TAG]))
    original.append(inherited)
    assert protection._rules(protection.Snapshot(original, ROLE, "v1"), [TAG]) == [3]
    inherited["conditions"]["ref_name"]["exclude"] = ["refs/tags/v12.0.00"]
    with pytest.raises(ValueError):
        protection._rules(protection.Snapshot(original, ROLE, "v1"), [TAG])


def test_only_the_outstanding_intent_is_exposed_and_recovery_is_sealed(
    setup: tuple[gate.Services, Admin],
) -> None:
    service, admin = setup
    with cleanup.tag_window(service.repo, admin, Admin(service.repo), remote=service) as window:
        assert [item.tag for item in window.items] == ["v12.0.0"]
        observed = window.check()
        assert observed.rules[:2] == rules()[:2]
        assert observed.rules[-1]["bypass_actors"] == [
            dict(actor_type="RepositoryRole", actor_id=ROLE, bypass_mode="always")
        ]
    assert admin.calls() == ["grant", "restore"]
    assert admin.inspect().rules == rules()
    directory = service.repo / "rules" / window.change.run
    ready = snapshot._read(directory / "ready.json")
    assert ready["pid"] != os.getpid()
    assert snapshot._read(directory / "restored.json")["verified"] is True
    assert protection._load(directory, ready["seal"]) == window.change
    (directory / "intent.json").write_text("{}")
    with pytest.raises(ValueError):
        protection._load(directory, ready["seal"])


def test_independent_deadline_works_while_the_ledger_writer_is_still_held(
    setup: tuple[gate.Services, Admin],
) -> None:
    service, admin = setup
    with (
        pytest.raises(cleanup.Blocked, match="restore"),
        cleanup.tag_window(
            service.repo, admin, Admin(service.repo), remote=service, seconds=2
        ) as window,
    ):
        receipt = service.repo / "rules" / window.change.run / "restored.json"
        while not receipt.exists() and time.time() < window.change.expires + 5:
            time.sleep(0.025)
        assert receipt.exists() and admin.inspect().rules == rules()
        window.check()
        pytest.fail("expired window")
    assert admin.calls() == ["grant", "restore"]


def _all_tags(root: Path, patch: pytest.MonkeyPatch) -> tuple[gate.Services, Admin]:
    rows = manifest.load_manifest(frozen=False)
    state = rules()[:2]
    for i, row in enumerate(rows[6:], 3):
        deletion = dict(rules()[-1], id=i)
        deletion["conditions"]["ref_name"]["include"] = ["refs/tags/" + row.source_tag]
        state.append(deletion)
    admin = Admin(root)
    admin.write(state)
    patch.setattr(gate, "RULES", admin.inspect().digest())
    service = gate.Services(root, patch)
    journal = Ledger(root)
    for row in service.rows[6:]:
        release = snapshot.cleanup_intents(row, service.originals[row.source_tag])["release"]
        journal._append(Event(release, "intent", "read-back", release.before))
        service.remove(release.exact_id)
        journal._append(Event(release, "verified", "continue-verification", "absent"))

    def read(item: ledger.Intent) -> ledger.Fact:
        if item.service == "rules":
            return ledger.Fact(item.exact_id, admin.inspect().digest())
        if item.service == "git":
            pair = service.tags.get(item.tag)
            return ledger.Fact(item.tag, fingerprint(pair) if pair else "absent")
        return service.read(item)

    patch.setattr(ledger, "read_live", read)
    return service, admin


@pytest.mark.parametrize("at", [1, 13, 25])
@pytest.mark.parametrize("fault", ["timeout", "cancel"])
def test_abort_restores_before_retry_or_any_other_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, at: int, fault: str
) -> None:
    service, admin = _all_tags(tmp_path, monkeypatch)
    before = admin.inspect()
    index = service.index

    def guarded_index() -> dict[str, list[Record]]:
        assert admin.inspect() == before
        return index()

    monkeypatch.setattr(service, "index", guarded_index)
    tags = [r.source_tag for r in service.rows[6:]]
    deleted: list[str] = []

    def remove(item: ledger.Intent, change: protection.Change) -> bool:
        assert item.tag == tags[len(deleted)]
        assert admin.inspect().rules == change.effective()
        pending = Ledger(tmp_path)._latest()[item.key]
        assert pending.intent == item and pending.state == "intent"
        assert fingerprint(service.tags.pop(item.tag)) == item.before
        admin.event(item.tag)
        deleted.append(item.tag)
        if len(deleted) == at:
            if fault == "cancel":
                raise KeyboardInterrupt
            raise TimeoutError("private detail")
        return True

    with pytest.raises(KeyboardInterrupt if fault == "cancel" else cleanup.Blocked):
        cleanup.issue_tags(tmp_path, admin, Admin(tmp_path), remove, remote=service)
    assert admin.calls() == ["grant", *tags[:at], "restore"]
    assert admin.inspect() == before
    for _ in range(2):
        plan = cleanup.gate(tmp_path, remote=service)
        assert plan["remaining"]["git"] == tags[at:]
    assert admin.calls() == ["grant", *tags[:at], "restore"]
    assert all(event.state == "verified" for event in Ledger(tmp_path)._latest().values())


def _die_in_request(root: Path) -> None:
    with pytest.MonkeyPatch.context() as patch:
        service, admin = _all_tags(root, patch)

        def interrupt(item: ledger.Intent, change: protection.Change) -> bool:
            assert Ledger(root)._latest()[item.key].state == "intent"
            admin.event(item.tag)
            service.tags.pop(item.tag)
            (root / "tags.json").write_text(json.dumps(service.tags))
            os._exit(73)

        cleanup.issue_tags(root, admin, Admin(root), interrupt, remote=service)


def test_hard_exit_is_recovered_before_any_pending_read(tmp_path: Path) -> None:
    worker = multiprocessing.get_context("spawn").Process(target=_die_in_request, args=(tmp_path,))
    worker.start()
    worker.join(15)
    assert worker.exitcode == 73
    admin = Admin(tmp_path)
    (directory,) = (tmp_path / "rules").iterdir()
    deadline = time.monotonic() + 10
    while not (directory / "restored.json").exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert admin.calls() == ["grant", "v1.0.0", "restore"]
    assert snapshot._read(directory / "ready.json")["pid"] != worker.pid
    baseline = snapshot._read(directory / "intent.json")["baseline"]
    assert admin.inspect().digest() == baseline
    seen: list[str] = []

    def restart(item: ledger.Intent) -> ledger.Fact:
        seen.append(item.service)
        if item.service == "rules":
            return ledger.Fact(item.exact_id, admin.inspect().digest())
        if item.service == "git":
            assert item.tag not in snapshot._read(tmp_path / "tags.json")
        return ledger.Fact(item.exact_id, "absent")

    for _ in range(2):
        seen.clear()
        events = Ledger(tmp_path).resume(restart, record=True)
        assert all(event.state == "verified" for event in events)
        assert seen[0] == "rules" and seen[-1] == "git"
        assert admin.calls() == ["grant", "v1.0.0", "restore"]


@pytest.mark.parametrize("fault", ["lost-reply", "not-applied"])
def test_recovery_timeout_reads_before_another_conditional_removal(
    setup: tuple[gate.Services, Admin], fault: str
) -> None:
    service, admin = setup
    with cleanup.tag_window(service.repo, admin, Admin(service.repo, fault), remote=service):
        pass
    assert admin.inspect().rules == rules()
    assert admin.calls() == (
        ["grant", "restore"] if fault == "lost-reply" else ["grant", "restore", "restore"]
    )


@pytest.mark.parametrize("fault", ["scope", "concurrent", "another-actor", "unknown", "crash"])
def test_only_a_separable_change_can_be_revoked_and_drift_freezes_writes(
    setup: tuple[gate.Services, Admin], fault: str
) -> None:
    service, admin = setup
    root = service.repo
    observer = Admin(root, "readback" if fault == "unknown" else fault)
    with (
        pytest.raises(cleanup.Blocked, match="restore"),
        cleanup.tag_window(root, admin, observer, remote=service) as window,
    ):
        state = admin.inspect().rules
        if fault == "scope":
            state[-1]["conditions"]["ref_name"]["include"].append("refs/tags/v0.1.0")
        if fault == "concurrent":
            state[1]["rules"].append({"type": "creation"})
        if fault == "another-actor":
            state[-1]["bypass_actors"].append(state[0]["bypass_actors"][0])
        admin.write(state)
    separable = fault in ("concurrent", "another-actor")
    if separable:
        state[-1]["bypass_actors"].remove(window.change.actor)
    assert admin.inspect().rules == state
    assert admin.calls() == (["grant", "restore"] if separable else ["grant"])
    directory = root / "rules" / window.change.run
    alert = snapshot._read(directory / "alert.json")
    assert alert["rules"] == [3] and alert["next_step"] == "restore-or-escalate"
    assert alert["risk"] and alert["last_step"] and "private" not in str(alert)
    # The ordinary service reports the pinned digest. Its view alone must not
    # release pending items after the independent observer failed to verify.
    service.calls.clear()
    for _ in range(2):
        events = Ledger(root).resume(service.read, record=True)
        assert len(events) == 1 and events[0].next_step == "restore-or-escalate"
        with pytest.raises(cleanup.Blocked, match="restore"):
            cleanup.gate(root, remote=service)
    assert service.calls == ["rules"] * 4

    # An independent administrator has now checked and resolved the conflict.
    # Review the sealed original intent twice, without another remote write.
    before = admin.calls()
    admin.write(rules())
    seal = snapshot._read(directory / "ready.json")["seal"]
    for _ in range(2):
        protection.review_recovery(directory, seal, Admin(root))
        assert snapshot._read(directory / "alert.json") == alert
        assert (directory / "restored.json").exists()
        assert admin.calls() == before
    assert Ledger(root)._rules(service.read).state == "verified"


def test_retry_requires_fresh_review_of_unchanged_tag_and_idle_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, admin = _all_tags(tmp_path, monkeypatch)
    tags = [r.source_tag for r in service.rows[6:]]
    attempted: list[str] = []

    def remove(item: ledger.Intent, change: protection.Change) -> bool:
        attempted.append(item.tag)
        if len(attempted) == 2:
            raise TimeoutError
        if len(attempted) == 3:
            assert change.refs == ["refs/tags/" + tag for tag in tags[1:]]
            assert Ledger(tmp_path)._latest()[item.key].state == "retry"
        service.tags.pop(item.tag)
        return True

    with pytest.raises(cleanup.Blocked):
        cleanup.issue_tags(tmp_path, admin, Admin(tmp_path), remove, remote=service)
    for _ in range(2):
        with pytest.raises(cleanup.Blocked, match="read-back"):
            cleanup.issue_tags(tmp_path, admin, Admin(tmp_path), remove, remote=service)
    assert attempted == tags[:2] and admin.calls() == ["grant", "restore"]

    def reviewed(item: ledger.Intent) -> bool:
        assert admin.calls() == ["grant", "restore"]
        return item.tag == tags[1]

    with pytest.raises(cleanup.Blocked, match="read-back"):
        cleanup.issue_tags(
            tmp_path, admin, Admin(tmp_path), remove, remote=service, retry_idle=lambda _: False
        )
    cleanup.issue_tags(
        tmp_path, admin, Admin(tmp_path), remove, remote=service, retry_idle=reviewed
    )
    assert attempted == tags[:2] + tags[1:]
    assert admin.calls() == ["grant", "restore"] * 2
    assert cleanup.gate(tmp_path, remote=service)["next_step"] == "pypi"
    with pytest.raises(cleanup.Blocked, match="remaining"):
        cleanup.issue_tags(tmp_path, admin, Admin(tmp_path), remove, remote=service)
    assert admin.calls() == ["grant", "restore"] * 2


@pytest.mark.parametrize("fault", ["oid", "commit", "not-applied", "refused", "rules"])
def test_first_change_or_failure_inside_window_stops_all_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    service, admin = _all_tags(tmp_path, monkeypatch)
    first, second = service.rows[6:8]

    def change_after_first(item: ledger.Intent, change: protection.Change) -> bool:
        admin.event(item.tag)
        assert item.tag == first.source_tag
        if fault == "refused":
            return False
        if fault != "not-applied":
            service.tags.pop(item.tag)
        if fault == "rules":
            admin.write(change.original.rules)
        if fault == "oid":
            service.tags[second.source_tag] = ("f" * 40, second.source_commit)
        if fault == "commit":
            service.tags[second.source_tag] = (second.source_oid, "f" * 40)
        return True

    with pytest.raises(cleanup.Blocked):
        cleanup.issue_tags(tmp_path, admin, Admin(tmp_path), change_after_first, remote=service)
    expected = ["grant", first.source_tag] + ([] if fault == "rules" else ["restore"])
    assert admin.calls() == expected
    assert ("cleanup", "git", second.source_tag) not in Ledger(tmp_path)._latest()
    for _ in range(2):
        if fault == "rules":
            assert (
                cleanup.gate(tmp_path, remote=service)["remaining"]["git"][0] == second.source_tag
            )
        else:
            with pytest.raises(cleanup.Blocked):
                cleanup.gate(tmp_path, remote=service)
    assert admin.calls() == expected


def test_verified_tag_cannot_be_retried_after_unknown_or_recreation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, admin = _all_tags(tmp_path, monkeypatch)
    row = service.rows[6]
    item = snapshot.cleanup_intents(row, service.originals[row.source_tag])["git"]
    journal = Ledger(tmp_path)
    journal._append(Event(item, "intent", "read-back", item.before))
    journal._append(Event(item, "verified", "continue-verification", "absent"))

    def unknown(candidate: ledger.Intent) -> ledger.Fact | None:
        return None if candidate == item else ledger.read_live(candidate)

    journal.resume(unknown, record=True)
    with (
        pytest.raises(cleanup.Blocked, match="read-back"),
        cleanup.tag_window(
            tmp_path, admin, Admin(tmp_path), remote=service, retry_idle=lambda _: True
        ),
    ):
        pytest.fail("recreated tag approved for deletion")


def test_ordinary_ledger_writer_cannot_delete_an_old_tag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, admin = _all_tags(tmp_path, monkeypatch)
    row = service.rows[6]
    item = snapshot.cleanup_intents(row, service.originals[row.source_tag])["git"]
    with pytest.raises(ValueError, match="window"):
        Ledger(tmp_path).issue(
            item, ledger.read_live, lambda: admin.event(item.tag), ledger.Access(True, True, True)
        )
    assert not (tmp_path / "calls").exists()


def test_restart_rechecks_role_in_the_bound_recovery_receipt(
    setup: tuple[gate.Services, Admin],
) -> None:
    service, admin = setup
    with cleanup.tag_window(service.repo, admin, Admin(service.repo), remote=service) as window:
        pass
    path = service.repo / "rules" / window.change.run / "restored.json"
    receipt = snapshot._read(path)
    receipt["readback"]["admin_role"] += 1
    path.write_text(json.dumps(receipt))

    def read(item: ledger.Intent) -> ledger.Fact:
        assert item.service == "rules", "untrusted receipt released pending requests"
        return service.read(item)

    events = Ledger(service.repo).resume(read)
    assert events[0].next_step == "restore-or-escalate"
