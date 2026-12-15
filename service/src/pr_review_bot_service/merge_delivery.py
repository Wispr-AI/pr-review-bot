from .config import switches
from .store import Store
from .worker import Worker

INTERVAL = 7_200_000


class MergeStore(Store):
    def can_notify(self, flags, kind):
        if kind in ("merge", "github"):
            return flags.get("merge_enabled") is True
        return super().can_notify(flags, kind)

    def due_at(self, kind, sent):
        if kind in ("merge", "github"):
            return sent + INTERVAL
        return None

    def can_act(self, flags, kind):
        return kind != "github" and super().can_act(flags, kind)

    def candidate(self, pr, flags, now):
        if pr["approvals"] and pr.get("merge_ready"):
            kind = "merge"
        elif pr["approvals"] == 0 and pr.get("github_ready"):
            kind = "github"
        else:
            return super().candidate(pr, flags, now)
        if not pr["open"] or pr["draft"] or not self.can_notify(flags, kind):
            return super().candidate(pr, flags, now)
        # Both buttons share one sequence for this head. Each approval change
        # needs a new row, even when returning to a recently retired kind.
        latest = self.one(
            """SELECT kind,sequence,due,status FROM notifications
              WHERE number=? AND subject=? AND kind IN ('merge','github')
              ORDER BY sequence DESC LIMIT 1""",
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
            if (
                latest["kind"] != kind
                or (latest["due"] and now >= latest["due"])
                or (restored and not latest["due"] and latest["status"] == "retired")
            ):
                seq += 1
        return (kind, pr["head"], seq)


class MergeWorker(Worker):
    def decorate(self, pr):
        if switches(self.cfg).get("merge_enabled") is True:
            if pr["approvals"]:
                pr["merge_ready"] = self.github.merge_ready(pr)
            elif pr["approvals"] == 0:
                pr["github_ready"] = self.github.github_ready(pr)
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
        if not super().review(pr, offer):
            return False
        # A waiting row can be clicked between a green build and the next sweep.
        return not self.decorate(pr).get("github_ready")

    def perform(self, pr, offer):
        if offer["kind"] == "merge":
            return self.github.merge(pr)
        return super().perform(pr, offer)
