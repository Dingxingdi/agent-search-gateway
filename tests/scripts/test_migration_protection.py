"""Administrator and independent recovery service share only a simulated rule store."""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

from scripts.release_migration import cleanup, ledger, protection, snapshot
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
        self.event("restore")
        state = self.inspect().rules
        for rule in state:
            if rule["id"] in change.ids:
                rule["bypass_actors"].remove(change.actor)
        self.write(state)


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
