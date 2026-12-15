import json
from pathlib import Path

import pytest
from test_store import click, deliver, env, snapshot  # noqa: F401

from pr_review_bot_service.merge_delivery import MergeStore


@pytest.fixture
def mergedb(env):  # noqa: F811
    db, clock, cfg = env
    db.close()
    flags = Path(cfg["switches_path"])
    flags.write_text(json.dumps(dict(json.loads(flags.read_text()), merge_enabled=True)))
    store = MergeStore(cfg, lambda: clock[0])
    clock[0] += 5
    yield store, clock
    store.close()


def eligible(**extra):
    return snapshot(**dict({"approvals": 1, "merge_ready": True}, **extra))


def test_mixed_rows_and_two_hour_deadline(mergedb):
    db, clock = mergedb
    first = deliver(db, [eligible(), snapshot(2)])
    assert {row["kind"] for row in first["rows"]} == {"merge", "draft"}
    old = {**click(first), "kind": "merge"}
    clock[0] += 7199
    db.observe([eligible(), snapshot(2)])
    assert not db.claim()
    clock[0] += 1
    db.observe([eligible(), snapshot(2)])
    assert db.admit(old)["status"] == "refused"
    edit = db.claim()
    assert edit["ts"] == "1.2"
    assert edit["rows"][0]["offer_id"] is None
    assert edit["rows"][1]["offer_id"] == first["rows"][1]["offer_id"]
    repeat = db.claim()
    assert repeat["ts"] is None and len(repeat["rows"]) == 1
    assert repeat["rows"][0]["offer_id"] != old["offer_id"]
    db.observe([eligible()])
    assert not db.claim()


def test_nothing_to_catch_up_when_checks_fail(mergedb):
    db, clock = mergedb
    deliver(db, [eligible()])
    clock[0] += 24000
    db.observe([eligible(merge_ready=False)])
    edit = db.claim()
    assert edit["ts"] == "1.2"
    assert not db.claim()
    db.complete(dict(id=edit["id"], version=edit["version"], result="sent", channel="D", ts="1.2"))
    db.observe([eligible()])
    assert len(db.claim()["rows"]) == 1
    assert not db.claim()


@pytest.mark.parametrize(
    "changes", [{}, {"head": "b" * 40}, {"base": "other"}, {"approvals": 0}, {"draft": True}]
)
def test_merge_click_revalidates_revision_and_target(mergedb, changes):
    from threading import Event
    from unittest.mock import Mock

    from test_worker import invoke

    from pr_review_bot_service.merge_delivery import MergeWorker

    db, _ = mergedb
    msg = deliver(db, [eligible()])
    data = {**click(msg), "kind": "merge"}
    assert db.admit(data)["status"] == "accepted"
    provider = Mock()
    provider.snapshot.return_value = eligible(**changes)
    provider.merge.return_value = "req1"
    worker = MergeWorker(db.cfg, provider, lambda *a, **k: invoke(db, *a, **k), Event())
    worker.confirm = lambda user: True
    assert worker.action()
    if changes:
        provider.merge.assert_not_called()
    else:
        assert provider.merge.call_args.args[0]["head"] == "a" * 40
    assert db.admit(data)["status"] == "duplicate"
    assert not worker.action()


@pytest.mark.parametrize("state", ["pending", "sending", "uncertain", "sent"])
def test_restore_quarantines_ambiguous_sends_and_resumes_others(mergedb, state, monkeypatch):
    from pr_review_bot_service.database import backup, restore

    db, clock = mergedb
    cfg = db.cfg
    monkeypatch.setattr("time.time", lambda: clock[0])
    db.observe([eligible()])
    if state != "pending":
        job = db.claim()
        if state != "sending":
            db.complete(
                dict(id=job["id"], version=job["version"], result=state, channel="D", ts="1.2")
            )
    backup(cfg)
    db.close()
    flags = Path(cfg["switches_path"])
    enabled = flags.read_text()
    flags.write_text("{}")
    restore(cfg)
    flags.write_text(enabled)
    restored = MergeStore(cfg, lambda: clock[0])
    clock[0] += 7199
    restored.observe([eligible()])
    assert not restored.claim()
    clock[0] += 1
    restored.observe([eligible()])
    assert bool(restored.claim()) == (state in ("pending", "sent"))
    restored.close()


def test_merge_read_failure_does_not_advance_sweep_or_post(mergedb):
    from threading import Event

    from test_worker import FakeGitHub, invoke

    from pr_review_bot_service.github import GitHubError
    from pr_review_bot_service.merge_delivery import MergeWorker

    db, clock = mergedb
    gh = FakeGitHub()
    gh.pr = eligible()
    gh.merge_ready = lambda pr: True
    worker = MergeWorker(db.cfg, gh, lambda *a, **k: invoke(db, *a, **k), Event())
    assert worker.scan()
    msg = db.claim()
    db.complete(dict(id=msg["id"], version=msg["version"], result="opened", channel="D", ts=None))
    clock[0] += 5

    def failed(pr):
        raise GitHubError("missing evidence")

    gh.merge_ready = failed
    assert worker.refresh()
    assert not db.claim()
    assert not worker.scan()
    assert db.metrics()["sweep_age"] == 5
    assert db.metrics()["incomplete_scans"] > 0
