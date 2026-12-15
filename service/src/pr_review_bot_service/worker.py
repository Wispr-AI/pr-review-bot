import json
import logging
import time
from pathlib import Path

from .config import recipient, switches
from .github import BudgetExceeded, Rejected
from .store import DAY, waiting

log = logging.getLogger(__name__)


def progress(db, **fields):
    with db.db:
        db.sql("UPDATE control SET " + ",".join(k + "=?" for k in fields), tuple(fields.values()))


def missing(db):
    return [
        r[0]
        for r in db.sql(
            "SELECT number FROM pr_state WHERE closed IS NULL AND seen<> (SELECT round FROM control) ORDER BY number"
        )
    ]


def cleanup(db):
    now = db.now()
    with db.db:
        db.sql("DELETE FROM deliveries WHERE expires<=?", (now,))
        db.sql("DELETE FROM audit WHERE occurred<?", (now - 90 * DAY,))
        db.sql(
            """DELETE FROM notifications WHERE number IN
             (SELECT number FROM pr_state WHERE closed<?) AND message IN
             (SELECT id FROM messages WHERE state IN ('sent','retired')) AND number NOT IN
             (SELECT number FROM actions WHERE state IN ('accepted','dispatching','uncertain'))""",
            (now - 30 * DAY,),
        )
        db.sql(
            "DELETE FROM messages WHERE NOT EXISTS(SELECT 1 FROM notifications WHERE message=messages.id)"
        )
        db.sql(
            "DELETE FROM pr_state WHERE closed<? AND number NOT IN (SELECT number FROM notifications)",
            (now - 30 * DAY,),
        )
    db.titles = {
        n: t for n, t in db.titles.items() if db.one("SELECT 1 FROM pr_state WHERE number=?", n)
    }


class Worker:
    def __init__(self, cfg, github, call, stop):
        self.cfg, self.github, self.call, self.stop = cfg, github, call, stop
        self.refresh_paused = False

    def review(self, pr, offer):
        return (
            offer["kind"] == "draft"
            and waiting(pr, self.call("now"))
            and pr["period"] == offer["subject"]
        )

    def perform(self, pr, offer):
        return self.github.draft(pr)

    def decorate(self, pr):
        return pr

    def confirm(self, user):
        nonce = self.call("begin_probe", user)
        end = time.monotonic() + 10
        while time.monotonic() < end and not self.stop.wait(0.1):
            active = self.call("poll_probe", nonce)
            if active is not None:
                return active
        return False

    def action(self):
        item = self.call("next_action")
        if item is None:
            return False
        a, offer = item
        self.github.begin_priority()

        def finish(state, reason, request=None):
            return self.call("transition", a, state, reason, request)

        if a["state"] == "uncertain":
            try:
                pr = self.github.snapshot(a["number"])
            except Exception:
                finish("uncertain", "read_failed")
                return True
            if (
                pr["draft"]
                or not pr["open"]
                or (offer["kind"] == "draft" and pr["period"] and pr["period"] != offer["subject"])
            ):
                finish("changed", "state_changed_actor_unconfirmed")
            else:
                finish("uncertain", "manual_check_required")
            return True
        if not self.call("allowed", offer, self.call("now")) or not self.confirm(offer["user"]):
            finish("rejected", "identity_or_gate")
            return True
        try:
            pr = self.github.snapshot(a["number"])
            valid = pr["author"] == offer["author"] and self.review(pr, offer)
        except Exception:
            valid = False
        if not valid or self.stop.is_set() or not finish("dispatching", "validated"):
            finish("rejected", "stale_or_unavailable")
            return True
        pr["_expires_at_ms"] = offer["expires"]
        try:
            request = self.perform(pr, offer)
        except Rejected:
            finish("rejected", "provider_refused")
        except Exception:
            finish("uncertain", "confirming")
        else:
            finish("succeeded", "confirmed", request)
        return True

    def refresh(self):
        if self.refresh_paused:
            return False
        work = self.call("next_refresh")
        if not work:
            return False
        mid, numbers = work
        self.github.resume_scan()
        snapshots = []
        for number in numbers:
            if self.stop.is_set() or self.call("next_action"):
                return False
            try:
                pr = self.decorate(self.github.snapshot(number))
                snapshots.append({**pr, "observed": self.call("now")})
            except BudgetExceeded:
                self.refresh_paused = True
                if snapshots:
                    self.call("refreshed", mid, snapshots)
                self.call("incomplete_scan")
                return False
            except Exception:
                self.call("invalidate", number)
                self.call("incomplete_scan")
        self.call("refreshed", mid, snapshots)
        return True

    def scan(self):
        self.github.begin_scan()
        self.refresh_paused = False
        self.refresh()  # Reserve the first reads for a group deferred by the previous budget.
        control = self.call("control")
        page, offset = control["page"], control["offset_in_page"]
        batch = []
        complete = not control["round_incomplete"]

        def flush():
            if batch:
                self.call("observe", batch)
                batch.clear()
            self.call(
                progress, page=page, offset_in_page=offset, round_incomplete=int(not complete)
            )

        def read(number):
            nonlocal complete
            try:
                pr = self.decorate(self.github.snapshot(number))
                batch.append({**pr, "observed": self.call("now")})
                if pr["open"] and not pr["draft"] and (pr["approvals"] is None or not pr["period"]):
                    complete = False
            except BudgetExceeded:
                raise
            except Exception:
                complete = False
                self.call("invalidate", number)
                log.warning("PR evidence unavailable")

        try:
            while page:
                pulls, more = self.github.list_open(page)
                flags = switches(self.cfg)
                for n, author in pulls[offset:]:
                    if self.stop.is_set() or self.call("next_action"):
                        flush()
                        return False
                    if recipient(self.cfg, flags, author):
                        read(n)
                    offset += 1
                page, offset = (page + 1 if more else 0), 0
            visited = {pr["number"] for pr in batch}
            for n in self.call(missing):
                if n in visited:
                    continue
                if self.stop.is_set() or self.call("next_action"):
                    flush()
                    return False
                read(n)
        except Exception:
            flush()
            self.call("incomplete_scan")
            log.warning("Scan interrupted")
            return False
        flush()
        fields = dict(page=1, offset_in_page=0, round=control["round"] + 1, round_incomplete=0)
        if complete:
            fields["last_sweep"] = self.call("now")
        else:
            self.call("incomplete_scan")
        self.call(progress, **fields)
        self.call(cleanup)
        return complete

    def run(self):
        due = 0
        while not self.stop.is_set():
            if self.action():
                continue
            if time.monotonic() >= due:
                due = time.monotonic() + 300
                self.scan()
            elif not self.refresh():
                self.stop.wait(0.5)
            self.stop.wait(0.25)


def heartbeat(cfg, call, github_throttles):
    path = Path(cfg["heartbeat_path"])
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(dict(call("metrics"), github_throttles=github_throttles)))
    tmp.replace(path)
