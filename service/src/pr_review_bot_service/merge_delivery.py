from .config import switches
from .store import Store
from .worker import Worker

INTERVAL = 7_200_000


class MergeStore(Store):
    def can_notify(self, flags, kind):
        if kind == "merge":
            return flags.get("merge_enabled") is True
        return super().can_notify(flags, kind)

    def due_at(self, kind, sent):
        if kind == "merge":
            return sent + INTERVAL
        return None

    def candidate(self, pr, flags, now):
        if not (
            pr.get("merge_ready")
            and pr["open"]
            and not pr["draft"]
            and pr["approvals"]
            and self.can_notify(flags, "merge")
        ):
            return super().candidate(pr, flags, now)
        latest = self.one(
            """SELECT sequence,due,status FROM notifications
              WHERE number=? AND subject=? AND kind='merge' ORDER BY sequence DESC LIMIT 1""",
            pr["number"],
            pr["head"],
        )
        restored = self.control()["restored"]
        if restored and now < restored + INTERVAL:
            return None
        if latest is None:
            seq = 1
        else:
            seq = latest["sequence"]
            if (latest["due"] and now >= latest["due"]) or (
                restored and not latest["due"] and latest["status"] == "retired"
            ):
                seq += 1
        return ("merge", pr["head"], seq)


class MergeWorker(Worker):
    def decorate(self, pr):
        if switches(self.cfg).get("merge_enabled") is True:
            pr["merge_ready"] = self.github.merge_ready(pr)
        return pr

    def review(self, pr, offer):
        if offer["kind"] == "merge":
            return (
                pr["open"]
                and not pr["draft"]
                and pr["head"] == offer["subject"]
                and pr["base"] == offer["base"]
                and bool(pr["approvals"])
            )
        return super().review(pr, offer)

    def perform(self, pr, offer):
        if offer["kind"] == "merge":
            return self.github.merge(pr)
        return super().perform(pr, offer)
