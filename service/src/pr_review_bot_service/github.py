"""Single-worker, repository-scoped GitHub App client. No automatic write retries."""

import random
import re
import time
from collections import OrderedDict, deque
from datetime import datetime
from pathlib import Path
from typing import ClassVar

import httpx
import jwt

from .config import switches


class GitHubError(RuntimeError):
    """Evidence unavailable, or a dispatched write could not be confirmed."""


class BudgetExceeded(GitHubError):
    """Yield the current sweep and retain its cursor."""


class Rejected(GitHubError):
    """Definitive refusal. No mutation to reconcile."""


def _timestamp(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise GitHubError("missing timezone")
    return int(parsed.timestamp())


def _id(value):
    if type(value) is not int or value <= 0:
        raise GitHubError("invalid provider ID")
    return str(value)


def ready_period(pull, events):
    if pull["state"] != "open" or pull["draft"] is not False:
        return None, None
    since, period = _timestamp(pull["created_at"]), pull["node_id"]
    closed = draft = False
    seen = set()
    previous = since
    for row in events:
        kind = row["event"]
        if kind not in {"closed", "reopened", "convert_to_draft", "ready_for_review"}:
            continue
        stamp, ident = _timestamp(row["created_at"]), _id(row["id"])
        if stamp < previous or ident in seen:
            return None, None
        seen.add(ident)
        previous = stamp
        if kind == "closed":
            if closed:
                return None, None
            closed = True
        elif kind == "reopened":
            if not closed:
                return None, None
            closed = False
        else:
            draft = kind == "convert_to_draft"
        if not closed and not draft:
            since, period = stamp, ident
    return (None, None) if closed or draft else (since, period)


def effective_reviewers(reviews, author, approved_bots):
    # The REST endpoint is chronological. A comment does not revoke a decision.
    decisions = {}
    for review in reviews:
        state = review["state"]
        if state in ("COMMENTED", "PENDING"):
            continue
        if state not in ("APPROVED", "DISMISSED", "CHANGES_REQUESTED"):
            return None
        user = review["user"]
        if not user or user.get("type") not in ("User", "Bot"):
            return None
        reviewer = _id(user["id"])
        if reviewer == author or (user["type"] == "Bot" and reviewer not in approved_bots):
            continue
        if state == "APPROVED":
            decisions[reviewer] = user
        else:
            decisions.pop(reviewer, None)
    return decisions


class GitHub:
    permissions: ClassVar = {"pull_requests": "write"}
    throttles = 0

    def __init__(self, config: dict, *, transport=None):
        self.config = config
        self.repo = config["repository"]
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", self.repo) or any(
            part in (".", "..") for part in self.repo.split("/")
        ):
            raise ValueError("invalid repository")
        self.http = httpx.Client(
            base_url="https://api.github.com",
            transport=transport,
            timeout=5,
            headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
        )
        self._tokens = {}
        self._blocked_until = 0
        self._priority_times = deque()
        self._events = OrderedDict()
        self.begin_scan()

    def begin_scan(self):
        self._priority = False
        self._remaining = 250

    def resume_scan(self):
        self._priority = False

    def begin_priority(self):
        self._priority = True

    def _charge(self):
        if time.time() < self._blocked_until:
            raise BudgetExceeded("GitHub backoff")
        if self._priority:
            now = time.monotonic()
            while self._priority_times and self._priority_times[0] <= now - 3600:
                self._priority_times.popleft()
            if len(self._priority_times) >= 500:
                raise BudgetExceeded("priority budget")
            self._priority_times.append(now)
        elif self._remaining:
            self._remaining -= 1
        else:
            raise BudgetExceeded("scan budget")

    def _request(self, method, path, token, *, headers=None, **kwargs):
        for attempt in range(4):
            self._charge()
            try:
                response = self.http.request(
                    method,
                    path,
                    headers={"Authorization": f"Bearer {token}", **(headers or {})},
                    **kwargs,
                )
            except httpx.HTTPError:
                if method != "GET" or attempt == 3:
                    raise GitHubError("transport failure") from None
            else:
                status = response.status_code
                if status == 429 or (
                    status == 403
                    and (
                        "retry-after" in response.headers
                        or response.headers.get("x-ratelimit-remaining") == "0"
                    )
                ):
                    self.throttles += 1
                    now = time.time()
                    self._blocked_until = max(
                        now + int(response.headers.get("retry-after", 60)),
                        int(response.headers.get("x-ratelimit-reset", 0)),
                    )
                    raise BudgetExceeded("GitHub throttling")
                if status < 500 or method != "GET" or attempt == 3:
                    if status == 401:
                        self._tokens.clear()
                    return response
            time.sleep(random.uniform(0, 0.2 * 2**attempt))
        raise GitHubError("unreachable")

    def _token(self, *, members=False):
        now = int(time.time())
        # Keep the optional organization lookup separate from repository writes.
        access, expires = self._tokens.get(members, (None, 0))
        if expires <= now + 60:
            config = self.config
            assertion = jwt.encode(
                {"iat": now - 60, "exp": now + 540, "iss": str(config["app_id"])},
                Path(config["private_key_file"]).read_bytes(),
                algorithm="RS256",
            )
            response = self._request(
                "POST",
                f"/app/installations/{int(config['installation_id'])}/access_tokens",
                assertion,
                json={
                    "repository_ids": [int(config["repo_id"])],
                    "permissions": {"members": "read"} if members else self.permissions,
                },
            )
            if members and response.status_code in (403, 422):
                # The optional organization grant may be absent. Never fall back
                # to the repository write token or suppress ordinary reminders.
                return None
            if response.status_code != 201:
                raise GitHubError("installation token unavailable")
            payload = response.json()
            access = payload["token"]
            self._tokens[members] = (access, _timestamp(payload["expires_at"]))
        return access

    def _get(self, path, **kwargs):
        return self._request("GET", f"/repos/{self.repo}{path}", self._token(), **kwargs)

    def _read(self, path, **params):
        response = self._get(path, params=params)
        if response.status_code != 200:
            raise GitHubError("read failed")
        return response.json()

    def _page(self, path, page, *, key=None, lifecycle=False, **params):
        cache_key = (path, page)
        prior = self._events.get(cache_key) if lifecycle and not self._priority else None
        response = self._get(
            path,
            params={"per_page": 100, "page": page, **params},
            headers={"If-None-Match": prior[0]} if prior else {},
        )
        if response.status_code == 304 and prior:
            return prior[1:]
        if response.status_code != 200:
            raise GitHubError("page unavailable")
        result = response.json()
        rows = result[key] if key else result
        if not isinstance(rows, list):
            raise GitHubError("invalid page")
        more = "next" in response.links or len(rows) == 100
        if more and not rows:
            raise GitHubError("pagination gap")
        if key and not more and (page - 1) * 100 + len(rows) != result["total_count"]:
            raise GitHubError("truncated page")
        if lifecycle:
            # Retain only lifecycle metadata, never review text or complete API responses.
            rows = [{k: item.get(k) for k in ("event", "created_at", "id")} for item in rows]
            if etag := response.headers.get("etag"):
                self._events[cache_key] = etag, rows, more
                if len(self._events) > 512:
                    self._events.popitem(last=False)
        return rows, more

    def _pages(self, path, **kwargs):
        page = 1
        while True:
            rows, more = self._page(path, page, **kwargs)
            yield from rows
            if not more:
                break
            page += 1

    def list_open(self, page: int) -> tuple[list[tuple[int, str]], bool]:
        rows, more = self._page("/pulls", page, state="open", sort="created", direction="asc")
        return [
            (_pull["number"], _id(_pull["user"]["id"])) for _pull in rows if _pull["draft"] is False
        ], more

    def _pull(self, number):
        pull = self._read(f"/pulls/{int(number)}")
        if pull["number"] != number or _id(pull["base"]["repo"]["id"]) != self.config["repo_id"]:
            raise GitHubError("repository or pull request changed")
        return pull

    def snapshot(self, number: int) -> dict:
        pull = self._pull(number)
        author = _id(pull["user"]["id"])
        active = pull["state"] == "open" and pull["draft"] is False
        since, period, count = None, None, None
        if active:
            since, period = ready_period(
                pull, self._pages(f"/issues/{number}/timeline", lifecycle=True)
            )
            reviewers = effective_reviewers(
                self._pages(f"/pulls/{number}/reviews"),
                author,
                self.config.get("approved_bot_ids", []),
            )
            count = len(reviewers) if reviewers is not None else None
        return {
            "merged": bool(pull.get("merged_at") or pull.get("merged") is True),
            "number": number,
            "author": author,
            "title": pull["title"],
            "head": pull["head"]["sha"],
            "base": pull["base"]["ref"],
            "open": pull["state"] == "open",
            "draft": pull["draft"],
            "ready_since": since,
            "period": period,
            "approvals": count,
            "node_id": pull["node_id"],
        }

    def merge_ready(self, snapshot):
        return False

    def _write(self, method, path, payload, snapshot, feature):
        try:
            token = self._token()
        except (GitHubError, OSError, ValueError, KeyError, TypeError, jwt.PyJWTError):
            raise Rejected("installation unavailable") from None
        flags = switches(self.config)
        if (
            flags.get("github_writes_enabled") is not True
            or flags.get(feature) is not True
            or snapshot["author"] not in flags.get("author_cohort", [])
            or (feature == "draft_enabled" and flags.get("reminders_enabled") is not True)
            or ("_expires_at_ms" in snapshot and snapshot["_expires_at_ms"] <= time.time() * 1000)
        ):
            raise Rejected("write disabled")
        try:
            response = self._request(method, path, token, json=payload)
        except BudgetExceeded:
            raise Rejected("request budget unavailable") from None
        if response.status_code in (400, 401, 403, 404, 405, 409, 422):
            raise Rejected("provider refused write")
        if response.status_code != 200:
            raise GitHubError("unconfirmed write")
        try:
            return response.json(), response.headers.get("x-github-request-id")
        except ValueError:
            raise GitHubError("invalid write response") from None

    def draft(self, snapshot):
        try:
            current = self.snapshot(snapshot["number"])
        except (GitHubError, OSError, ValueError, KeyError, TypeError, jwt.PyJWTError):
            raise Rejected("draft evidence unavailable") from None
        if (
            not current["period"]
            or current["approvals"] != 0
            or any(current[k] != snapshot[k] for k in ("period", "author", "node_id"))
        ):
            raise Rejected("draft no longer eligible")
        query = """mutation($id: ID!) {
          convertPullRequestToDraft(input: {pullRequestId: $id}) { pullRequest { id isDraft } }
        }"""
        payload, request_id = self._write(
            "POST",
            "/graphql",
            {"query": query, "variables": {"id": current["node_id"]}},
            snapshot,
            "draft_enabled",
        )
        result = ((payload.get("data") or {}).get("convertPullRequestToDraft") or {}).get(
            "pullRequest"
        )
        if (
            payload.get("errors")
            or not result
            or result.get("id") != current["node_id"]
            or result.get("isDraft") is not True
        ):
            raise GitHubError("draft unconfirmed")
        return request_id
