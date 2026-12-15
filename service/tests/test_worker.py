import json
import threading
from pathlib import Path

import pytest
from test_store import click, deliver, env, snapshot  # noqa: F401

from pr_review_bot_service import ipc
from pr_review_bot_service.worker import Worker


class FakeGitHub:
    def __init__(self):
        self.pr = snapshot()
        self.writes = []

    def begin_scan(self):
        pass

    def resume_scan(self):
        pass

    def begin_priority(self):
        pass

    def list_open(self, page):
        return [(1, "7"), (3, "10")], False

    def snapshot(self, n):
        assert n == 1
        return self.pr

    def draft(self, pr):
        self.writes.append(pr["number"])


def invoke(db, method, *args, **kwargs):
    if callable(method):
        return method(db, *args, **kwargs)
    return getattr(db, method)(*args, **kwargs)


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "approval",
        "draft",
        "period",
        "author",
        "write_off",
        "disabled",
        "inactive",
        "timeout",
    ],
)
def test_click_rechecks_live_evidence(env, change):  # noqa: F811
    db, now, cfg = env
    now[0] += 10
    provider = FakeGitHub()
    worker = Worker(cfg, provider, lambda *a, **k: invoke(db, *a, **k), threading.Event())
    assert worker.scan()
    msg = db.claim()
    db.complete(dict(id=msg["id"], version=msg["version"], channel="D", ts="1.2", result="sent"))
    assert db.admit(click(msg))["status"] == "accepted"
    worker.confirm = lambda user: change != "inactive"
    if change == "approval":
        provider.pr["approvals"] = 1
    if change == "period":
        provider.pr["period"] = "new"
    if change == "draft":
        provider.pr["draft"] = True
    if change == "author":
        provider.pr["author"] = "9"
    if change == "write_off":
        path = Path(cfg["switches_path"])
        path.write_text(json.dumps(dict(json.loads(path.read_text()), github_writes_enabled=False)))
    if change == "disabled":
        Path(cfg["switches_path"]).write_text("bad")
    if change == "timeout":

        def timeout(pr):
            provider.writes.append(1)
            raise TimeoutError

        provider.draft = timeout
    assert worker.action()
    assert provider.writes == ([1] if change in ("none", "timeout") else [])
    if change == "disabled":
        assert db.claim() == {}
        return
    assert db.claim()["rows"][0]["status"] == {"none": "succeeded", "timeout": "uncertain"}.get(
        change, "rejected"
    )
    if change == "timeout":
        now[0] += 400
        assert worker.action()
        assert provider.writes == [1]
        assert db.busy(1)


def test_stale_lease_and_receipt(env):  # noqa: F811
    db, now, cfg = env
    now[0] += 5
    db.observe([snapshot()])
    job = db.claim()
    receipt = dict(id=job["id"], version=job["version"], channel="D", ts=None, result="opened")
    db.complete(receipt)
    assert not db.claim()
    db.refreshed(job["id"], [snapshot()])
    new = db.claim()
    assert new["channel"] == "D" and new["version"] != job["version"]
    db.complete({**receipt, "ts": "1.2", "result": "sent"})
    assert db.admit(click(new))["status"] == "refused"
    db.complete({**receipt, "ts": "1.2", "result": "sent", "version": new["version"]})
    assert db.admit(click(new))["status"] == "accepted"


def test_fixed_protocol_and_clock(env):  # noqa: F811
    import time

    db, _, _ = env
    data = dict(
        v=1,
        op="health",
        data={"connected": True, "slack_throttles": 2, "admission_ms": 30},
        deadline=time.monotonic_ns() + 1_000_000_000,
    )
    assert ipc.dispatch(db, data)["connected"]
    for mutation in (
        dict(op="execute"),
        dict(v=2),
        dict(deadline=1),
        dict(data={"connected": "false"}),
    ):
        with pytest.raises(ValueError):
            ipc.dispatch(db, {**data, **mutation})
    with pytest.raises(ValueError):
        ipc.encode({"text": "x" * 65536})


def test_wait_restarts_only_for_new_period(env):  # noqa: F811
    db, now, cfg = env
    now[0] += 10
    deliver(db, [snapshot()])
    db.observe([snapshot(draft=True, period=None, ready_since=None)])
    update = db.claim()
    assert update["rows"][0]["status"] == "retired"
    db.complete(
        dict(id=update["id"], version=update["version"], result="sent", channel="D", ts="1.2")
    )
    now[0] += 8000
    db.observe([snapshot(period="B", ready_since=now[0] - 7201)])
    assert db.claim()["rows"][0]["status"] == "active"


def test_ambiguous_identity_and_disabled_switches(env):  # noqa: F811
    db, now, cfg = env
    now[0] += 1
    cfg["authors"]["8"] = "U"
    db.observe([snapshot()])
    assert not db.claim()
    cfg["authors"].pop("8")
    flags = json.loads(Path(cfg["switches_path"]).read_text())
    flags["github_writes_enabled"] = False
    Path(cfg["switches_path"]).write_text(json.dumps(flags))
    msg = deliver(db, [snapshot()])
    assert msg["rows"][0]["offer_id"] is None


@pytest.mark.parametrize("op", ["claim_notification", "validate_notification"])
def test_mismatched_transport_cannot_read_titles(env, op):  # noqa: F811
    import time

    db, _, cfg = env
    data = {"app": cfg["app"], "team": "wrong"}
    if op == "validate_notification":
        data.update(id="m", version=1)
    with pytest.raises(PermissionError):
        ipc.dispatch(db, dict(v=1, op=op, data=data, deadline=time.monotonic_ns() + 1_000_000_000))


def test_slow_scan_rechecks_stale_group_and_releases_fresh_sibling(env):  # noqa: F811
    db, now, cfg = env
    now[0] += 5
    gh = FakeGitHub()
    gh.list_open = lambda page: ([(1, "7"), (2, "7")], False)
    reads = []

    def read(n):
        reads.append(n)
        now[0] += 61
        return snapshot(n)

    gh.snapshot = read
    worker = Worker(cfg, gh, lambda *a, **k: invoke(db, *a, **k), threading.Event())
    assert worker.scan()
    assert worker.scan()
    assert reads == [1, 2, 1, 2]
    job = db.claim()
    db.complete(dict(id=job["id"], version=job["version"], result="opened", channel="D", ts=None))
    assert not db.claim()
    assert worker.refresh()
    assert [r["number"] for r in db.claim()["rows"]] == [2]
    assert worker.refresh()
    assert [r["number"] for r in db.claim()["rows"]] == [1]


def test_approval_during_delivery_drops_only_changed_row(env):  # noqa: F811
    db, now, cfg = env
    now[0] += 5
    db.observe([snapshot(), snapshot(2)])
    job = db.claim()
    db.complete(dict(id=job["id"], version=job["version"], result="opened", channel="D", ts=None))
    gh = FakeGitHub()
    gh.snapshot = lambda n: snapshot(n, approvals=int(n == 1))
    worker = Worker(cfg, gh, lambda *a, **k: invoke(db, *a, **k), threading.Event())
    assert worker.refresh()
    assert [r["number"] for r in db.claim()["rows"]] == [2]


def test_incomplete_round_survives_budget_pause_and_restart(env):  # noqa: F811
    from pr_review_bot_service.github import BudgetExceeded, GitHubError
    from pr_review_bot_service.store import Store

    db, now, cfg = env
    gh = FakeGitHub()
    gh.list_open = lambda page: ([(1, "7"), (2, "7")], False)

    def failed(n):
        if n == 1:
            raise GitHubError("incomplete evidence")
        raise BudgetExceeded("pause")

    gh.snapshot = failed
    worker = Worker(cfg, gh, lambda *a, **k: invoke(db, *a, **k), threading.Event())
    assert not worker.scan()
    assert db.control()["offset_in_page"] == 1
    db.close()
    db = Store(cfg, lambda: now[0])
    try:
        gh.snapshot = snapshot
        assert not worker.scan()
        assert db.control()["last_sweep"] is None
        assert worker.scan()
        assert db.control()["last_sweep"] == db.now()
    finally:
        db.close()


def test_heartbeat_contains_only_bounded_operational_values(env, tmp_path):  # noqa: F811
    from pr_review_bot_service.worker import heartbeat

    db, now, cfg = env
    now[0] += 1
    db.health(dict(connected=True, admission_ms=20, slack_throttles=7))
    msg = deliver(db, [snapshot()])
    db.admit(click(msg))
    now[0] += 3
    assert db.metrics()["oldest_seconds"] == 3
    db.transition(db.next_action()[0], "rejected", "stale")
    cfg["heartbeat_path"] = tmp_path / "heartbeat.json"
    heartbeat(cfg, lambda *a: invoke(db, *a), 4)
    report = json.loads(cfg["heartbeat_path"].read_text())
    assert report["rejected"] == 1 and report["oldest_seconds"] == 0
    assert (report["github_throttles"], report["slack_throttles"], report["admission_ms"]) == (
        4,
        7,
        20,
    )
    assert all(isinstance(v, (int, bool)) or v is None for v in report.values())
