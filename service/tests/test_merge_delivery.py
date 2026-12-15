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


def test_bypass_link_groups_with_approved_and_never_issues_an_offer(mergedb):
    from pr_review_bot_service.blocks import render

    db, clock = mergedb
    pr = snapshot(github_ready=True)
    msg = deliver(db, [pr, eligible(number=2, github_ready=True), snapshot(3)])
    assert [r["kind"] for r in msg["rows"]] == ["github", "merge", "draft"]
    ready, link, merge, waiting, _, draft = render(msg["rows"])["blocks"]
    assert ready["text"]["text"] == "Ready to merge (2)"
    assert link["accessory"]["text"]["text"] == "Merge on GitHub"
    assert link["accessory"]["url"] == f"https://github.com/{db.cfg['repository']}/pull/1"
    assert "value" not in link["accessory"] and msg["rows"][0]["offer_id"] is None
    assert merge["accessory"]["text"]["text"] == "Merge PR"
    assert "url" not in merge["accessory"]
    assert "Waiting for approval (1)" in waiting["text"]["text"]
    assert draft["accessory"]["text"]["text"] == "Convert to draft"
    assert db.one("SELECT count(*) FROM offers")[0] == 2
    clock[0] += 7199
    db.observe([pr])
    assert not db.claim()
    clock[0] += 1
    db.observe([pr])
    edit = db.claim()
    assert "accessory" not in render(edit["rows"])["blocks"][1]
    assert db.claim()["rows"][0]["kind"] == "github"


def test_approval_replaces_link_and_revocation_removes_merge_offer(mergedb):
    db, _ = mergedb
    link = snapshot(github_ready=True)
    deliver(db, [link])
    db.observe([eligible()])
    assert db.claim()["rows"][0]["status"] == "retired"
    message = db.claim()
    assert message["rows"][0]["kind"] == "merge"
    db.complete(
        dict(id=message["id"], version=message["version"], result="sent", channel="D", ts="3.4")
    )
    db.observe([link])
    assert db.admit({**click(message), "kind": "merge", "ts": "3.4"})["status"] == "refused"


def test_worker_selects_approval_before_bypass(mergedb):
    from threading import Event
    from unittest.mock import Mock

    from pr_review_bot_service.merge_delivery import MergeWorker

    db, _ = mergedb
    provider = Mock()
    provider.merge_ready.return_value = provider.github_ready.return_value = True
    worker = MergeWorker(db.cfg, provider, Mock(), Event())
    assert worker.decorate(snapshot(approvals=1))["merge_ready"]
    provider.github_ready.assert_not_called()
    assert worker.decorate(snapshot())["github_ready"]
    assert not worker.decorate(snapshot(approvals=None)).get("github_ready")
    assert provider.github_ready.call_count == 1
    assert provider.merge_ready.call_count == 1


def test_waiting_click_cannot_draft_newly_ready_bypass_pr(mergedb):
    from threading import Event
    from unittest.mock import Mock

    from test_worker import invoke

    from pr_review_bot_service.merge_delivery import MergeWorker

    db, _ = mergedb
    message = deliver(db, [snapshot()])
    assert db.admit(click(message))["status"] == "accepted"
    provider = Mock()
    provider.snapshot.return_value = snapshot()
    provider.github_ready.return_value = True
    worker = MergeWorker(db.cfg, provider, lambda *a, **k: invoke(db, *a, **k), Event())
    worker.confirm = lambda user: True
    assert worker.action()
    provider.draft.assert_not_called()
    provider.merge.assert_not_called()


def test_link_is_read_only_even_with_unknown_action_switch(mergedb):
    db, _ = mergedb
    flags = Path(db.cfg["switches_path"])
    flags.write_text(json.dumps(dict(json.loads(flags.read_text()), github_enabled=True)))
    msg = deliver(db, [snapshot(github_ready=True)])
    assert msg["rows"][0]["offer_id"] is None
    assert db.one("SELECT count(*) FROM offers")[0] == 0
    db.observe([snapshot(github_ready=False)])
    assert db.claim()["rows"][0]["status"] == "retired"
    assert db.claim()["rows"][0]["kind"] == "draft"


@pytest.mark.parametrize("first_kind", ["merge", "github"])
def test_approval_changes_do_not_reuse_a_retired_sequence(mergedb, first_kind):
    from pr_review_bot_service.blocks import render

    db, clock = mergedb
    other_kind = "merge" if first_kind == "github" else "github"
    states = {"merge": eligible(), "github": snapshot(github_ready=True)}
    labels = {"merge": "Merge PR", "github": "Merge on GitHub"}
    offers = set()
    for index, kind in enumerate((first_kind, other_kind, first_kind, other_kind)):
        clock[0] += 300
        db.observe([states[kind]])
        if index:
            edit = db.claim()
            assert edit["ts"] == f"{index}.1" and edit["rows"][0]["status"] == "retired"
            db.complete(
                dict(
                    id=edit["id"],
                    version=edit["version"],
                    result="sent",
                    channel="D",
                    ts=edit["ts"],
                )
            )
        message = db.claim()
        assert message and message["ts"] is None
        (row,) = message["rows"]
        assert row["kind"] == kind
        assert render([row])["blocks"][1]["accessory"]["text"]["text"] == labels[kind]
        if kind == "merge":
            assert row["offer_id"] and row["offer_id"] not in offers
            offers.add(row["offer_id"])
        else:
            assert row["offer_id"] is None
        db.complete(
            dict(
                id=message["id"],
                version=message["version"],
                result="sent",
                channel="D",
                ts=f"{index + 1}.1",
            )
        )
        db.observe([states[kind]])
        assert not db.claim()
