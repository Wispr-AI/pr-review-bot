import json
from pathlib import Path

import pytest

from pr_review_bot_service.store import Store, backup, initialize, restore


def snapshot(number=1, **extra):
    return dict(
        dict(
            number=number,
            author="7",
            open=True,
            draft=False,
            approvals=0,
            title="Example",
            ready_since=100,
            period="A",
            head="a" * 40,
            base="main",
        ),
        **extra,
    )


@pytest.fixture
def env(tmp_path):
    cfg = dict(
        team="T",
        app="A",
        repository="sample/example",
        repo_id="42",
        authors={"7": "U", "8": "V"},
        db_path=str(tmp_path / "live.db"),
        backup_path=str(tmp_path / "backup.db"),
        switches_path=str(tmp_path / "switches.json"),
    )
    flags = dict(
        notifications_enabled=True,
        reminders_enabled=True,
        draft_enabled=True,
        github_writes_enabled=True,
        author_cohort=["7", "8"],
    )
    initialize(cfg)
    Path(cfg["switches_path"]).write_text(json.dumps(flags))
    clock = [7300]
    db = Store(cfg, lambda: clock[0])
    yield db, clock, cfg
    db.close()


def deliver(db, rows):
    db.observe(rows)
    msg = db.claim()
    assert msg and msg["rows"]
    db.complete(dict(id=msg["id"], version=msg["version"], result="sent", channel="D", ts="1.2"))
    return msg


def click(msg):
    return dict(
        offer_id=msg["rows"][0]["offer_id"],
        envelope_id="env",
        kind="draft",
        team="T",
        user=msg["user"],
        app="A",
        channel="D",
        ts="1.2",
    )


def test_clock_and_grouping(env):
    db, now, cfg = env
    db.observe([snapshot()])
    assert not db.claim()
    now[0] += 1
    first = deliver(db, [snapshot(), snapshot(2), snapshot(3, author="8")])
    assert [r["number"] for r in first["rows"]] == [1, 2]
    assert db.claim()["user"] == "V"
    db.observe([snapshot(head="b" * 40)])
    assert not db.claim()
    db.observe([snapshot(approvals=1)])
    assert db.admit(click(first))["status"] == "refused"
    update = db.claim()
    assert update["ts"] == "1.2"
    assert update["rows"][0]["offer_id"] is None
    assert update["rows"][1]["offer_id"] == first["rows"][1]["offer_id"]


@pytest.mark.parametrize("key", ["team", "user", "app", "channel", "ts", "kind", "offer_id"])
def test_binding_and_double_click(env, key):
    db, now, cfg = env
    now[0] += 2
    data = click(deliver(db, [snapshot()]))
    assert db.admit({**data, key: "wrong"})["status"] == "refused"
    action = db.admit(data)
    assert action["status"] == "accepted"
    duplicate = db.admit({**data, "envelope_id": "again"})
    assert duplicate["status"] == "duplicate"
    assert duplicate["id"] == action["id"]
    assert db.admit(data) == duplicate


def test_ambiguous_group_post_is_never_replayed(env):
    db, now, cfg = env
    now[0] += 5
    db.observe([snapshot(), snapshot(2)])
    assert db.claim()
    db.close()
    resumed = Store(cfg, lambda: now[0])
    now[0] += 18000
    resumed.observe([snapshot(), snapshot(2)])
    assert not resumed.claim()
    assert resumed.metrics()["uncertain"] == 1
    resumed.close()


def test_restore_invalidates_offers(env):
    db, now, cfg = env
    now[0] += 5
    data = click(deliver(db, [snapshot()]))
    backup(cfg)
    db.close()
    with pytest.raises(ValueError):
        restore(cfg)
    flags = Path(cfg["switches_path"])
    enabled = flags.read_text()
    flags.write_text("{}")
    restore(cfg)
    flags.write_text(enabled)
    resumed = Store(cfg, lambda: now[0])
    assert resumed.admit(data)["status"] == "refused"
    resumed.close()


def test_dispatch_rechecks_lease_and_cohort(env):
    db, now, cfg = env
    now[0] += 10
    db.observe([snapshot()])
    job = db.claim()
    args = job["id"], job["version"]
    assert db.validate_notification(*args)["valid"]
    flags = Path(cfg["switches_path"])
    flags.write_text(json.dumps(dict(json.loads(flags.read_text()), author_cohort=[])))
    assert not db.validate_notification(*args)


def test_failed_commit_rolls_back_admission(env):
    import sqlite3

    db, now, cfg = env
    now[0] += 10
    data = click(deliver(db, [snapshot()]))

    def reject_commit(operation, name, *args):
        if operation == sqlite3.SQLITE_TRANSACTION and name == "COMMIT":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    db.db.set_authorizer(reject_commit)
    with pytest.raises(sqlite3.DatabaseError):
        db.admit(data)
    db.db.set_authorizer(None)
    assert not db.next_action()
    assert db.admit(data)["status"] == "accepted"


def test_unsent_cohort_removal_releases_intent(env):
    db, now, cfg = env
    now[0] += 5
    db.observe([snapshot()])
    path = Path(cfg["switches_path"])
    original = path.read_text()
    path.write_text(json.dumps(dict(json.loads(original), author_cohort=[])))
    assert not db.claim()
    path.write_text(original)
    db.observe([snapshot()])
    assert db.claim()["rows"][0]["offer_id"]


def test_rejection_needs_fresh_consent_in_existing_row(env):
    db, now, cfg = env
    now[0] += 5
    first = deliver(db, [snapshot()])
    assert db.admit(click(first))["status"] == "accepted"
    db.transition(db.next_action()[0], "rejected", "provider_refused")
    db.observe([snapshot()])
    edit = db.claim()
    assert edit["ts"] == "1.2"
    assert edit["rows"][0]["offer_id"] and edit["rows"][0]["offer_id"] != click(first)["offer_id"]


def test_restore_preserves_inflight_delivery_uncertainty(env):
    db, now, cfg = env
    now[0] += 5
    db.observe([snapshot()])
    assert db.claim()
    backup(cfg)
    db.close()
    Path(cfg["switches_path"]).write_text("{}")
    restore(cfg)
    resumed = Store(cfg, lambda: now[0])
    assert resumed.metrics()["uncertain"] == 1
    resumed.close()
