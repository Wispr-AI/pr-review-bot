import json

import httpx
import pytest

from pr_review_bot_service.github import BudgetExceeded, GitHub, GitHubError, Rejected

SHA = "a" * 40
REPO = "/repos/example/demo"
PULL = "/pulls/8"
EVENTS = "/issues/8/timeline"
REVIEWS = PULL + "/reviews"


def event(kind, suffix):
    return {"id": suffix, "event": kind, "created_at": f"2025-01-01T00:00:{suffix:02}Z"}


def review(state, uid=2, kind="User"):
    return {"state": state, "user": {"id": uid, "type": kind, "login": "reviewer"}}


class Provider:
    """Exercise the HTTP boundary without credentials or a network."""

    def __init__(self, tmp_path):
        key = tmp_path / "key"
        key.write_text("mock")
        switches = tmp_path / "switches"
        switches.write_text(
            json.dumps(
                {
                    "github_writes_enabled": True,
                    "draft_enabled": True,
                    "reminders_enabled": True,
                    "merge_enabled": True,
                    "author_cohort": ["1"],
                }
            )
        )
        self.config = {
            "repository": "example/demo",
            "repo_id": "5",
            "app_id": "9",
            "installation_id": "7",
            "private_key_file": str(key),
            "switches_path": str(switches),
        }
        self.pull = {
            "number": 8,
            "node_id": "PR_8",
            "state": "open",
            "draft": False,
            "title": "An edit",
            "created_at": "2025-01-01T00:00:00Z",
            "user": {"id": 1, "login": "dev"},
            "head": {"sha": SHA},
            "base": {"ref": "main", "sha": "b" * 40, "repo": {"id": 5}},
        }
        self.data = {PULL: self.pull, EVENTS: [], REVIEWS: []}
        self.requests = []
        self.writes = []
        self.token_scopes = []
        self.transport = httpx.MockTransport(self.handle)

    def handle(self, request):
        path = request.url.path.removeprefix(REPO)
        self.requests.append(path)
        if path == "/app/installations/7/access_tokens":
            self.token_scopes.append(json.loads(request.content))
            return httpx.Response(201, json={"token": "stub", "expires_at": "2099-01-01T00:00:00Z"})
        if request.method != "GET" and not (
            path == "/graphql" and json.loads(request.content)["query"].startswith("query")
        ):
            self.writes.append((path, json.loads(request.content)))
        value = self.data[path]
        if callable(value):
            return value(request)
        return httpx.Response(200, json=value, headers={"X-GitHub-Request-Id": "req"})


@pytest.fixture
def provider(tmp_path, monkeypatch):
    monkeypatch.setattr("jwt.encode", lambda *a, **kw: "fake")
    return Provider(tmp_path)


@pytest.fixture
def github(provider):
    return GitHub(provider.config, transport=provider.transport)


def test_discovery_and_token_restrictions(github, provider):
    provider.data["/pulls"] = [provider.pull, dict(provider.pull, number=9, draft=True)]
    assert github.list_open(1) == ([(8, "1")], False)
    assert provider.token_scopes[0]["repository_ids"] == [5]
    assert "contents" not in provider.token_scopes[0]["permissions"]
    assert not github.merge_ready(github.snapshot(8))
    assert not hasattr(github, "merge")


def test_lifecycle_across_pages_and_conditional_scan(github, provider):
    def events(request):
        if request.headers.get("if-none-match") == '"stable"':
            return httpx.Response(304)
        if request.url.params["page"] == "1":
            return httpx.Response(
                200,
                json=[event("convert_to_draft", 1)],
                headers={
                    "Link": '<https://api.github.com/x?page=2>; rel="next"',
                    "ETag": '"stable"',
                },
            )
        return httpx.Response(
            200, json=[event("ready_for_review", 2), event("closed", 3), event("reopened", 4)]
        )

    provider.data[EVENTS] = events
    first = github.snapshot(8)
    assert first["ready_since"] == 1735689604
    provider.pull["head"]["sha"] = "c" * 40
    again = github.snapshot(8)
    assert first["period"] and first["period"] == again["period"]
    assert again["head"] == "c" * 40
    assert provider.requests.count(EVENTS) == 4


@pytest.mark.parametrize(
    ("reviews", "expected"),
    [
        ([review("APPROVED", 1), review("APPROVED", 3, "Bot")], 0),
        ([review("APPROVED"), review("CHANGES_REQUESTED")], 0),
        ([review("APPROVED"), review("COMMENTED")], 1),
        ([review("APPROVED"), review("DISMISSED")], 0),
        ([review("CHANGES_REQUESTED"), review("APPROVED"), review("APPROVED", 3)], 2),
        ([review("NEW_UNKNOWN_STATE")], None),
        ([{"state": "APPROVED", "user": None}], None),
    ],
)
def test_effective_reviews(github, provider, reviews, expected):
    provider.data[REVIEWS] = reviews
    assert github.snapshot(8)["approvals"] == expected


def test_incomplete_page_or_inconsistent_clock_is_never_eligible(github, provider):
    provider.data[EVENTS] = [event("convert_to_draft", 1)]
    assert github.snapshot(8)["period"] is None
    provider.data[EVENTS] = lambda r: httpx.Response(403)
    with pytest.raises(GitHubError):
        github.snapshot(8)


def test_draft_rechecks_period_but_allows_push(github, provider):
    original = github.snapshot(8)
    provider.pull["head"]["sha"] = "d" * 40
    provider.data["/graphql"] = {
        "data": {"convertPullRequestToDraft": {"pullRequest": {"id": "PR_8", "isDraft": True}}}
    }
    assert github.draft(original) == "req"
    assert provider.writes[0][1]["variables"] == {"id": "PR_8"}
    provider.data[EVENTS] = [event("convert_to_draft", 1), event("ready_for_review", 2)]
    with pytest.raises(Rejected):
        github.draft(original)
    assert len(provider.writes) == 1


def test_no_replay_after_timeout_and_live_kill_switch(github, provider, tmp_path):
    original = github.snapshot(8)

    def timeout(request):
        raise httpx.ReadTimeout("lost")

    provider.data["/graphql"] = timeout
    with pytest.raises(GitHubError) as exc:
        github.draft(original)
    assert not isinstance(exc.value, Rejected)
    (tmp_path / "switches").write_text("{}")
    with pytest.raises(Rejected):
        github.draft(original)
    assert len(provider.writes) == 1


def test_caps_include_token_and_failed_attempts(github, provider):
    provider.data["/pulls"] = []
    github.begin_scan()
    for _ in range(249):
        github.list_open(1)
    with pytest.raises(BudgetExceeded):
        github.list_open(1)
    github.begin_priority()
    assert github.list_open(1) == ([], False)
    assert len(provider.requests) == 251


def test_final_write_fence(github, provider, tmp_path):
    snapshot = github.snapshot(8)
    provider.data["/graphql"] = {}
    with pytest.raises(Rejected):
        github.draft(dict(snapshot, _expires_at_ms=10))
    flags = json.loads((tmp_path / "switches").read_text())
    flags["reminders_enabled"] = False
    (tmp_path / "switches").write_text(json.dumps(flags))
    with pytest.raises(Rejected):
        github.draft(snapshot)
    assert not provider.writes
    provider.pull.update(state="closed", merged_at="2025-01-01T00:00:00Z")
    assert github.snapshot(8)["merged"]
