import time
from collections import defaultdict

from .config import recipient, switches
from .database import backup, check, connect, initialize, restore, token

__all__ = ["Store", "backup", "initialize", "restore"]
DAY = 86_400_000
BUSY = "('accepted','dispatching','uncertain')"


def waiting(pr, now):
    return (
        pr["open"]
        and not pr["draft"]
        and pr["approvals"] == 0
        and pr["period"]
        and pr["ready_since"] is not None
        and now - pr["ready_since"] * 1000 > 7_200_000
    )


class Store:
    def __init__(self, cfg, clock=time.time):
        self.cfg = cfg
        self.clock = clock
        self.db = connect(cfg["db_path"])
        self.sql = self.db.execute
        check(self.db, cfg)
        if self.sql("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
            raise ValueError("WAL required")
        self.titles = {}
        self.generation = self.control()["generation"]
        self.connected_at = 0
        self.admission_ms = self.slack_throttles = 0
        self.outcomes = dict(succeeded=0, rejected=0, changed=0)
        self.refused = 0
        self.incomplete = 0
        self.probe = None
        self.verified = {}
        self.post_checks = {}
        with self.db:
            self.sql("UPDATE messages SET state='uncertain' WHERE state='sending'")
            self.sql("UPDATE actions SET state='uncertain' WHERE state='dispatching'")
            self.sql("UPDATE pr_state SET observed=0")

    def close(self):
        self.db.close()

    def now(self):
        return int(self.clock() * 1000)

    def one(self, sql, *args):
        return self.sql(sql, args).fetchone()

    def control(self):
        return self.one("SELECT * FROM control")

    def busy(self, n):
        return self.one(f"SELECT id FROM actions WHERE number=? AND state IN {BUSY}", n)

    def can_act(self, flags, kind):
        return (
            flags.get("github_writes_enabled") is True
            and flags.get(kind + "_enabled") is True
            and (kind != "draft" or flags.get("reminders_enabled") is True)
        )

    def candidate(self, pr, flags, now):
        if flags.get("reminders_enabled") is True and waiting(pr, now):
            return ("draft", pr["period"], 1)
        return None

    def lifetime(self, kind):
        return DAY

    def touch(self, mid):
        self.sql(
            """UPDATE messages SET dirty=1,version=version+1 WHERE id=? AND state='sending'""",
            (mid,),
        )
        self.sql(
            """UPDATE messages SET state='pending',version=version+1 WHERE id=? AND state IN ('pending','sent')""",
            (mid,),
        )

    def retire(self, row):
        self.sql(
            "UPDATE offers SET state='invalidated' WHERE notification=? AND state IN ('active','pending')",
            (row["id"],),
        )
        self.sql("UPDATE notifications SET status='retired' WHERE id=?", (row["id"],))
        self.touch(row["message"])

    def offer(self, nid, pr, kind):
        self.sql(
            "INSERT INTO offers VALUES(?,?,?,?,?,NULL,'pending')",
            (token(), nid, self.generation, pr["author"], pr["base"]),
        )

    def observe(self, prs):
        now = self.now()
        flags = switches(self.cfg)
        control = self.control()
        groups = defaultdict(list)
        with self.db:
            for pr in {p["number"]: p for p in prs}.values():
                n = pr["number"]
                author = pr["author"]
                user = recipient(self.cfg, flags, author)
                self.titles[n] = pr["title"][:160]
                self.sql(
                    """INSERT INTO pr_state VALUES(?,?,?,?,?,?,?,?,?,?)
                  ON CONFLICT(number) DO UPDATE SET author=excluded.author,head=excluded.head,
                  base=excluded.base,period=excluded.period,ready_since=excluded.ready_since,
                  approvals=excluded.approvals,observed=excluded.observed,
                  closed=CASE WHEN ? THEN NULL ELSE coalesce(closed,excluded.closed) END,seen=excluded.seen""",
                    (
                        n,
                        author,
                        pr["head"],
                        pr["base"],
                        pr["period"],
                        pr["ready_since"],
                        pr["approvals"],
                        pr.get("observed", now),
                        None if pr["open"] else now,
                        control["round"],
                        pr["open"],
                    ),
                )
                if self.busy(n):
                    continue
                candidate = (
                    self.candidate(pr, flags, now)
                    if user and flags.get("notifications_enabled") is True
                    else None
                )
                blocked = False
                for row in self.sql(
                    """SELECT n.*,m.state AS delivery,m.user,o.id AS oid,o.expires,o.base AS target
                     FROM notifications n JOIN messages m ON m.id=n.message
                     LEFT JOIN offers o ON o.notification=n.id AND o.state IN ('pending','active')
                     WHERE n.number=? AND (n.status IN ('active','inactive','rejected') OR m.state IN ('uncertain','sending'))""",
                    (n,),
                ).fetchall():
                    if row["delivery"] in ("uncertain", "sending"):
                        blocked = True
                    same = (
                        candidate
                        and (row["kind"], row["subject"], row["sequence"]) == candidate
                        and row["user"] == user
                    )
                    if not same:
                        if row["status"] in ("active", "inactive"):
                            self.retire(row)
                        continue
                    blocked = True
                    enabled = self.can_act(flags, row["kind"])
                    if row["oid"] and (
                        not enabled
                        or (row["expires"] and row["expires"] <= now)
                        or row["target"] != pr["base"]
                    ):
                        self.retire(row)
                    elif enabled == bool(row["oid"]):
                        continue
                    if enabled:
                        self.offer(row["id"], pr, row["kind"])
                    self.sql(
                        "UPDATE notifications SET status=? WHERE id=?",
                        ("active" if enabled else "inactive", row["id"]),
                    )
                    self.touch(row["message"])
                if not candidate or blocked:
                    continue
                kind, subject, seq = candidate
                if (
                    kind == "draft"
                    and control["restored"]
                    and pr["ready_since"] * 1000 <= control["restored"]
                ):
                    continue
                if self.one(
                    "SELECT 1 FROM notifications WHERE number=? AND kind=? AND subject=? AND sequence=?",
                    n,
                    *candidate,
                ):
                    continue
                groups[user].append((pr, kind, subject, seq))
            for user, items in groups.items():
                for start in range(0, len(items), 20):
                    mid = token()
                    self.sql(
                        "INSERT INTO messages(id,user,updated) VALUES(?,?,?)", (mid, user, now)
                    )
                    for pr, kind, subject, seq in items[start : start + 20]:
                        active = self.can_act(flags, kind)
                        nid = token()
                        self.sql(
                            "INSERT INTO notifications VALUES(?,?,?,?,?,?,NULL,NULL,?,?,?)",
                            (
                                nid,
                                pr["number"],
                                mid,
                                kind,
                                subject,
                                seq,
                                "active" if active else "inactive",
                                pr["ready_since"],
                                pr["head"],
                            ),
                        )
                        if active:
                            self.offer(nid, pr, kind)

    def next_refresh(self):
        # Opening a DM does not authorize posting. Only return work that is due
        # and can actually be sent, using the same bounded provider budget as scans.
        now = self.now()
        self.post_checks = {k: v for k, v in self.post_checks.items() if v > now}
        if switches(self.cfg).get("notifications_enabled") is not True:
            return None
        for m in self.sql(
            """SELECT id,version FROM messages WHERE state='pending'
            AND channel IS NOT NULL AND ts IS NULL AND retry_at<=? ORDER BY updated,rowid""",
            (now,),
        ):
            if (m["id"], m["version"]) in self.post_checks:
                continue
            numbers = [
                r[0]
                for r in self.sql(
                    """SELECT number FROM notifications
                WHERE message=? AND status IN ('active','inactive') ORDER BY rowid""",
                    (m["id"],),
                )
            ]
            if numbers:
                return m["id"], numbers
        return None

    def refreshed(self, mid, snapshots):
        self.observe(snapshots)
        now = self.now()
        message = self.one(
            "SELECT * FROM messages WHERE id=? AND state='pending' AND ts IS NULL", mid
        )
        if not message:
            return
        # A slow provider must not hold back fresh siblings. Recheck older rows
        # separately, keeping their existing intent and deduplication key.
        with self.db:
            rows = self.sql(
                """SELECT n.id,p.observed,n.number FROM notifications n JOIN pr_state p USING(number)
                WHERE n.message=? AND n.status IN ('active','inactive')""",
                (mid,),
            ).fetchall()
            checked = {pr["number"] for pr in snapshots}
            stale = [r for r in rows if r["number"] not in checked or now - r["observed"] >= 60_000]
            if stale and len(stale) < len(rows):
                other = token()
                self.sql(
                    "INSERT INTO messages(id,user,channel,updated) VALUES(?,?,?,?)",
                    (other, message["user"], message["channel"], now),
                )
                for r in stale:
                    self.sql("UPDATE notifications SET message=? WHERE id=?", (other, r["id"]))
            if len(stale) < len(rows):
                self.post_checks[mid, message["version"]] = (
                    min(r["observed"] for r in rows if r not in stale) + 60_000
                )

    def claim(self):
        now = self.now()
        flags = switches(self.cfg)
        if self.probe and self.probe["until"] > now:
            return {"verify_user": self.probe["user"], "nonce": self.probe["nonce"]}
        with self.db:
            self.sql(
                "UPDATE messages SET state='uncertain' WHERE state='sending' AND updated<?",
                (now - 60_000,),
            )
            if flags.get("notifications_enabled") is not True:
                return {}
            for m in self.sql(
                "SELECT * FROM messages WHERE state='pending' AND retry_at<=? ORDER BY updated,rowid LIMIT 100",
                (now,),
            ).fetchall():
                rows = []
                stale = False
                for row in self.sql(
                    """SELECT n.*,p.author,p.observed,o.id AS oid,o.expires FROM notifications n
                    JOIN pr_state p USING(number) LEFT JOIN offers o ON o.notification=n.id
                    AND o.state IN ('active','pending') WHERE message=? ORDER BY n.rowid""",
                    (m["id"],),
                ).fetchall():
                    if recipient(self.cfg, flags, row["author"]) != m["user"]:
                        self.retire(row)
                        if not m["ts"]:
                            self.sql("DELETE FROM notifications WHERE id=?", (row["id"],))
                        continue
                    status = row["status"]
                    oid = row["oid"]
                    if not m["ts"] and status == "retired":
                        self.sql("DELETE FROM notifications WHERE id=?", (row["id"],))
                        continue
                    if status in ("active", "inactive"):
                        if not self.can_notify(flags, row["kind"]):
                            self.retire(row)
                            stale = True
                            continue
                        if oid and (
                            not self.can_act(flags, row["kind"])
                            or (row["expires"] and now >= row["expires"])
                        ):
                            status, oid = "inactive", None
                    n = row["number"]
                    rows.append(
                        dict(
                            number=n,
                            title=self.titles.get(n, "Pull request"),
                            url=f"https://github.com/{self.cfg['repository']}/pull/{n}",
                            ready_since=row["started"],
                            head=row["revision"],
                            kind=row["kind"],
                            offer_id=oid,
                            status=status,
                        )
                    )
                if stale:
                    continue
                if not rows:
                    self.sql("UPDATE messages SET state='retired' WHERE id=?", (m["id"],))
                    continue
                if m["channel"] and not m["ts"]:
                    if self.post_checks.pop((m["id"], m["version"]), 0) <= now:
                        continue
                version = m["version"] + 1
                self.sql(
                    "UPDATE messages SET state='sending',leased=?,version=?,updated=?,dirty=0 WHERE id=?",
                    (version, version, now, m["id"]),
                )
                return dict(
                    id=m["id"],
                    version=version,
                    channel=m["channel"],
                    ts=m["ts"],
                    user=m["user"],
                    rows=rows,
                )
        return {}

    def can_notify(self, flags, kind):
        return flags.get("reminders_enabled") is True and kind == "draft"

    def validate_notification(self, id, version):
        # Recheck the lease after Slack membership lookup, immediately before dispatch.
        flags = switches(self.cfg)
        now = self.now()
        message = self.one(
            """SELECT * FROM messages WHERE id=? AND state='sending' AND leased=?
               AND version=? AND updated>?""",
            id,
            version,
            version,
            now - 60_000,
        )
        if not message or flags.get("notifications_enabled") is not True:
            return {}
        rows = self.sql(
            """SELECT n.kind,n.status,p.author,p.observed FROM notifications n
               JOIN pr_state p USING(number) WHERE n.message=?""",
            (id,),
        ).fetchall()
        for row in rows:
            if recipient(self.cfg, flags, row["author"]) != message["user"]:
                return {}
            if row["status"] in ("active", "inactive"):
                if not self.can_notify(flags, row["kind"]):
                    return {}
                if not message["ts"] and now - row["observed"] > 60_000:
                    return {}
        return {"valid": bool(rows)}

    def complete(self, data):
        now = self.now()
        mid = data["id"]
        with self.db:
            m = self.one(
                "SELECT * FROM messages WHERE id=? AND state='sending' AND leased=?",
                mid,
                data["version"],
            )
            if not m:
                return {}
            channel, ts = data.get("channel"), data.get("ts")
            result = data["result"]
            state = "uncertain"
            delay = 0
            if result == "opened" and not m["channel"] and channel and not ts:
                self.sql("UPDATE messages SET channel=? WHERE id=?", (channel, mid))
                state = "pending"
            elif result == "retry":
                delay = max(1, min(3600, data.get("retry_after", 5))) * 1000
                state = "pending"
            elif result == "refused":
                state = "retired"
                for row in self.sql(
                    "SELECT * FROM notifications WHERE message=?", (mid,)
                ).fetchall():
                    self.retire(row)
                if not m["ts"]:
                    self.sql("DELETE FROM notifications WHERE message=?", (mid,))
            elif (
                result == "sent"
                and channel
                and ts
                and (not m["channel"] or channel == m["channel"])
                and (not m["ts"] or ts == m["ts"])
            ):
                state = "pending" if m["dirty"] else "sent"
                self.sql("UPDATE messages SET channel=?,ts=? WHERE id=?", (channel, ts, mid))
                for row in self.sql(
                    "SELECT * FROM notifications WHERE message=?", (mid,)
                ).fetchall():
                    end = self.lifetime(row["kind"])
                    sent = row["sent"] or now
                    due = self.due_at(row["kind"], sent)
                    self.sql(
                        "UPDATE notifications SET sent=?,due=? WHERE id=?", (sent, due, row["id"])
                    )
                    if row["status"] == "active":
                        self.sql(
                            "UPDATE offers SET state='active',expires=? WHERE notification=? AND state='pending'",
                            (due or now + end, row["id"]),
                        )
            self.sql(
                "UPDATE messages SET state=?,updated=?,retry_at=?,leased=NULL WHERE id=?",
                (state, now, now + delay, mid),
            )
        return {"status": "ok"}

    def due_at(self, kind, sent):
        return None

    def bind(self, oid):
        return self.one(
            """SELECT o.*,n.number,n.kind,n.subject,n.message,n.status,m.channel,m.ts,m.user
              FROM offers o JOIN notifications n ON n.id=o.notification JOIN messages m ON m.id=n.message
              WHERE o.id=?""",
            oid,
        )

    def allowed(self, row, now):
        flags = switches(self.cfg)
        return (
            row["generation"] == self.generation
            and row["expires"]
            and now < row["expires"]
            and self.can_act(flags, row["kind"])
            and recipient(self.cfg, flags, row["author"]) == row["user"]
        )

    def audit(self, aid, row, result, req=None):
        self.sql(
            """INSERT INTO audit(action,actor,number,operation,subject,occurred,result,request_id)
                     VALUES(?,?,?,?,?,?,?,?)""",
            (aid, row["user"], row["number"], row["kind"], row["subject"], self.now(), result, req),
        )

    def admit(self, data):
        now = self.now()
        refused = {"status": "refused"}
        with self.db:
            row = self.bind(data["offer_id"])
            if not row or data["app"] != self.cfg["app"] or data["team"] != self.cfg["team"]:
                return refused
            if any(not row[k] or row[k] != data[k] for k in ("user", "kind", "channel", "ts")):
                return refused
            old = self.one("SELECT id FROM actions WHERE offer=?", row["id"])
            seen = self.one("SELECT action FROM deliveries WHERE envelope=?", data["envelope_id"])
            if seen and (not old or old[0] != seen[0]):
                return refused
            if old:
                return {"status": "duplicate", "id": old[0]}
            if row["state"] != "active" or not self.allowed(row, now) or self.busy(row["number"]):
                return refused
            if self.one(f"SELECT count(*) FROM actions WHERE state IN {BUSY}")[0] >= 100:
                return refused
            aid = token()
            self.sql("UPDATE offers SET state='consumed' WHERE id=?", (row["id"],))
            self.sql(
                "INSERT INTO actions(id,offer,number,actor,state,accepted) VALUES(?,?,?,?,'accepted',?)",
                (aid, row["id"], row["number"], row["user"], now),
            )
            self.sql(
                "INSERT INTO deliveries VALUES(?,?,?)", (data["envelope_id"], aid, now + 7 * DAY)
            )
            self.sql("UPDATE notifications SET status='pending' WHERE id=?", (row["notification"],))
            self.touch(row["message"])
            self.audit(aid, row, "accepted")
        return {"status": "accepted", "id": aid}

    def next_action(self):
        now = self.now()
        action = self.one(
            """SELECT * FROM actions WHERE state IN ('accepted','uncertain') AND next_check<=?
                        ORDER BY state,accepted LIMIT 1""",
            now,
        )
        if not action:
            return None
        return dict(action), dict(self.bind(action["offer"]))

    def begin_probe(self, user):
        self.probe = dict(nonce=token(), user=user, until=self.now() + 10_000)
        return self.probe["nonce"]

    def verify(self, data):
        if (
            self.probe
            and self.probe["user"] == data["user"]
            and self.probe["nonce"] == data["nonce"]
        ):
            self.verified = {
                data["nonce"]: data["active"] is True and self.now() < self.probe["until"]
            }
            self.probe = None
        return {}

    def poll_probe(self, nonce):
        return self.verified.pop(nonce, None)

    def transition(self, action, state, reason, request_id=None):
        now = self.now()
        with self.db:
            row = self.bind(action["offer"])
            if state == "dispatching" and not self.allowed(row, now):
                return False
            terminal = state in ("succeeded", "rejected", "changed")
            self.sql(
                """UPDATE actions SET state=?,reason=?,completed=?,request_id=?,next_check=? WHERE id=?""",
                (state, reason, now if terminal else None, request_id, now + 300_000, action["id"]),
            )
            if state != "dispatching" and row["status"] != state:
                self.sql(
                    "UPDATE notifications SET status=? WHERE id=?", (state, row["notification"])
                )
                self.touch(row["message"])
            self.audit(action["id"], row, reason, request_id)
        if terminal:
            self.outcomes[state] += 1
        return True

    def metrics(self):
        now = self.now()
        last = self.control()["last_sweep"]
        oldest = self.one(f"SELECT min(accepted) FROM actions WHERE state IN {BUSY}")[0]
        return dict(
            timestamp=now // 1000,
            connected=bool(self.connected_at and now - self.connected_at < 60_000),
            sweep_age=(now - last) // 1000 if last else None,
            pending=self.one(f"SELECT count(*) FROM actions WHERE state IN {BUSY}")[0],
            uncertain=self.one("SELECT count(*) FROM actions WHERE state='uncertain'")[0]
            + self.one("SELECT count(*) FROM messages WHERE state='uncertain'")[0],
            incomplete_scans=self.incomplete,
            refused=self.refused,
            oldest_seconds=max(0, (now - oldest) // 1000) if oldest is not None else 0,
            admission_ms=self.admission_ms,
            slack_throttles=self.slack_throttles,
            **self.outcomes,
        )

    def incomplete_scan(self):
        self.incomplete += 1

    def invalidate(self, number):
        with self.db:
            for row in self.sql(
                "SELECT * FROM notifications WHERE number=? AND status IN ('active','inactive')",
                (number,),
            ).fetchall():
                self.retire(row)
            self.sql("UPDATE pr_state SET observed=0 WHERE number=?", (number,))

    def health(self, data):
        self.admission_ms = data["admission_ms"]
        self.slack_throttles = data["slack_throttles"]
        self.connected_at = self.now() if data["connected"] else 0
        return self.metrics()
