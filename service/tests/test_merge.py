import json
from hashlib import sha256

import pytest
from test_github import PULL, REVIEWS, SHA, Provider, review

from pr_review_bot_service.github import GitHubError, Rejected
from pr_review_bot_service.merge import MergeGitHub

BASE = "b" * 40
MERGE = "c" * 40
RULES = "/rules/branches/main"
CLASSIC = "/branches/main/protection"
TREE = "/git/trees/" + BASE
RESULT = "/git/trees/" + MERGE
ACTOR = "/collaborators/dev/permission"
CHECKS = "/commits/" + MERGE + "/check-runs"
STATUSES = "/commits/" + MERGE + "/statuses"
COMMIT = "/git/commits/" + MERGE
FILES = PULL + "/files"


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr("jwt.encode", lambda *a, **kw: "fake")
    p = Provider(tmp_path)
    p.pull.update(
        mergeable=True,
        mergeable_state="clean",
        merge_commit_sha=MERGE,
        changed_files=1,
        auto_merge=None,
    )
    p.data.update(
        {
            "": {"id": 5, "allow_squash_merge": True},
            REVIEWS: [review("APPROVED")],
            "/graphql": {
                "data": {
                    "node": {
                        "id": "PR_8",
                        "stack": None,
                        "mergeQueue": None,
                        "headRefOid": SHA,
                        "baseRefOid": BASE,
                        "reviewDecision": "APPROVED",
                    },
                    "rateLimit": {"remaining": 100},
                }
            },
            "/collaborators/reviewer/permission": {"user": {"id": 2}, "permission": "write"},
            ACTOR: {"user": {"id": 1}, "permission": "write"},
            CLASSIC: {
                "required_status_checks": {
                    "contexts": ["build"],
                    "checks": [{"context": "build", "app_id": 42}],
                },
                "enforce_admins": {"enabled": True},
                "restrictions": None,
            },
            RULES: [
                {
                    "type": "required_status_checks",
                    "ruleset_id": 11,
                    "parameters": {
                        "required_status_checks": [{"context": "build", "integration_id": 42}]
                    },
                }
            ],
            "/rulesets/11": {"id": 11, "enforcement": "active", "bypass_actors": []},
            TREE: {
                "truncated": False,
                "tree": [
                    {
                        "path": ".github/workflows/all.yml",
                        "type": "blob",
                        "mode": "100644",
                        "sha": "d" * 40,
                    }
                ],
            },
            COMMIT: {"sha": MERGE, "parents": [{"sha": BASE}, {"sha": SHA}]},
            CHECKS: {
                "total_count": 1,
                "check_runs": [
                    {
                        "head_sha": MERGE,
                        "name": "build",
                        "app": {"id": 42},
                        "status": "completed",
                        "conclusion": "success",
                    }
                ],
            },
            STATUSES: [{"context": "deploy", "state": "success", "creator": {"id": 80}}],
            FILES: [{"filename": "docs/notes.md", "status": "added"}],
            PULL + "/merge": {"merged": True, "sha": "e" * 40},
        }
    )
    p.data[RESULT] = {
        "truncated": False,
        "tree": [
            dict(p.data[TREE]["tree"][0]),
            {"path": "docs/notes.md", "type": "blob", "mode": "100644", "sha": "f" * 40},
        ],
    }
    manifest = {
        "repo_id": "5",
        "base": "main",
        "author_ids": ["1"],
        "races_accepted": True,
        "effects": ["build on push"],
        "expires_at": 4102444800,
        "allowed_paths": ["docs/"],
        "trusted_paths": [".github/"],
        "trusted_sha256": digest([[".github/workflows/all.yml", "100644", "d" * 40]]),
        "policy_sha256": digest([p.data[CLASSIC], p.data[RULES], [p.data["/rulesets/11"]]]),
        "checks": {"build": {"app_id": 42}, "deploy": {"creator_id": 80}},
    }
    path = tmp_path / "manifest"
    path.write_text(json.dumps(manifest))
    p.config.update(merge_manifest_file=str(path))
    gh = MergeGitHub(p.config, transport=p.transport)
    return p, gh, gh.snapshot(8), manifest, path


def test_squash_uses_authorized_sha_and_once_only(setup):
    provider, gh, snapshot, _, _ = setup
    assert gh.merge_ready(snapshot)
    assert gh.merge(snapshot) == "req"
    assert provider.writes == [(PULL + "/merge", {"sha": SHA, "merge_method": "squash"})]


@pytest.mark.parametrize(
    "problem",
    [
        "stack",
        "classic_queue",
        "unknown_review",
        "candidate",
        "failing",
        "wrong_app",
        "wrong_creator",
        "same_name_fails",
        "missing_check",
        "changed_policy",
        "queue",
        "bypass",
        "actor",
        "reviewer",
        "restricted_actor",
        "bad_rename",
        "deleted",
        "missing_file",
        "unknown_tree",
        "unknown_candidate",
        "candidate_workflow_change",
        "candidate_outside_allowlist",
        "candidate_mode_change",
        "changed_automation",
        "wrong_revision",
        "retarget",
        "draft",
        "dismissed",
        "race",
        "expired",
        "no_effects",
        "wrong_repo",
        "unknown_conclusion",
    ],
)
def test_denies_unsafe_or_incomplete_evidence(setup, problem):
    p, gh, snapshot, manifest, path = setup
    run = p.data[CHECKS]["check_runs"][0]
    match problem:
        case "stack":
            p.data["/graphql"]["data"]["node"]["stack"] = {"id": "stack"}
        case "classic_queue":
            p.data["/graphql"]["data"]["node"]["mergeQueue"] = {"id": "queue"}
        case "unknown_review":
            p.data["/graphql"]["data"]["node"]["reviewDecision"] = "REVIEW_REQUIRED"
        case "candidate":
            p.data[COMMIT]["parents"].reverse()
        case "failing":
            run["conclusion"] = "failure"
            p.data[CHECKS.replace(MERGE, SHA)] = {
                "total_count": 1,
                "check_runs": [dict(run, conclusion="success", head_sha=SHA)],
            }
        case "wrong_app":
            run["app"]["id"] = 44
        case "wrong_creator":
            p.data[STATUSES][0]["creator"]["id"] = 44
        case "same_name_fails":
            manifest["checks"]["build"]["creator_id"] = 80
            p.data[STATUSES].append({"context": "build", "state": "failure", "creator": {"id": 80}})
        case "missing_check":
            p.data[CHECKS]["total_count"] = 2
        case "changed_policy":
            p.data[CLASSIC]["enforce_admins"]["enabled"] = False
        case "queue":
            p.data[RULES].append({"type": "merge_queue", "ruleset_id": 11})
        case "bypass":
            p.data["/rulesets/11"]["bypass_actors"] = [{"actor_type": "Integration", "actor_id": 9}]
        case "actor":
            p.data[ACTOR]["user"]["id"] = 7
        case "reviewer":
            p.data["/collaborators/reviewer/permission"]["permission"] = "read"
        case "restricted_actor":
            p.data[CLASSIC]["restrictions"] = {"users": [], "apps": [{"id": 9}]}
        case "bad_rename":
            p.data[FILES][0].update(status="renamed", previous_filename=".github/workflows/a.yml")
        case "deleted":
            p.data[FILES][0].update(status="removed", filename="ops/run.sh")
        case "missing_file":
            p.pull["changed_files"] = 2
        case "unknown_tree":
            p.data[TREE]["truncated"] = True
        case "unknown_candidate":
            p.data[RESULT]["truncated"] = True
        case "candidate_workflow_change":
            p.data[RESULT]["tree"][0]["sha"] = "9" * 40
        case "candidate_outside_allowlist":
            p.data[RESULT]["tree"][1]["path"] = "ops/notes.md"
        case "candidate_mode_change":
            p.data[RESULT]["tree"][0]["mode"] = "100755"
        case "changed_automation":
            p.data[TREE]["tree"][0]["sha"] = "a" * 40
        case "wrong_revision":
            p.pull["head"]["sha"] = "e" * 40
        case "retarget":
            p.pull["base"]["ref"] = "other"
        case "draft":
            p.pull["draft"] = True
        case "dismissed":
            p.data[REVIEWS].append(review("DISMISSED"))
        case "race":
            manifest["races_accepted"] = False
        case "expired":
            manifest["expires_at"] = 10
        case "no_effects":
            manifest["effects"] = []
        case "wrong_repo":
            manifest["repo_id"] = "6"
        case "unknown_conclusion":
            run["conclusion"] = "unknown"
    if problem in ("queue", "bypass", "restricted_actor"):
        manifest["policy_sha256"] = digest(
            [p.data[CLASSIC], p.data[RULES], [p.data["/rulesets/11"]]]
        )
    path.write_text(json.dumps(manifest))
    with pytest.raises(Rejected):
        gh.merge(snapshot)
    assert not p.writes


def test_unconfirmed_merge_is_not_replayed(setup):
    p, gh, snapshot, _, _ = setup
    p.data[PULL + "/merge"] = {"merged": False}
    with pytest.raises(GitHubError) as exc:
        gh.merge(snapshot)
    assert not isinstance(exc.value, Rejected)
    assert len(p.writes) == 1


@pytest.mark.parametrize("problem", ["policy", "checks", "graphql"])
def test_missing_merge_evidence_is_distinct_from_a_negative_decision(setup, problem):
    import httpx

    p, gh, snapshot, _, _ = setup
    if problem == "policy":
        p.data[CLASSIC] = lambda _: httpx.Response(403)
    elif problem == "checks":
        p.data[CHECKS]["total_count"] = 2
    else:
        p.data["/graphql"]["errors"] = [{"message": "unknown"}]
    with pytest.raises(GitHubError):
        gh.merge_ready(snapshot)
    assert not p.writes


RULESET = "/rulesets/11"
UPDATED = "2026-01-01T00:00:00Z"


def reviewed_policy(setup):
    p, gh, snapshot, manifest, path = setup
    p.data[CLASSIC]["enforce_admins"]["enabled"] = False
    p.data[CLASSIC]["required_pull_request_reviews"] = {
        "required_approving_review_count": 1,
        "bypass_pull_request_allowances": {"apps": [], "users": [], "teams": [{"id": 73}]},
    }
    p.data[RULESET].update(
        current_user_can_bypass="never",
        updated_at=UPDATED,
        bypass_actors=[{"actor_type": "DeployKey", "actor_id": None, "bypass_mode": "always"}],
    )
    manifest["reviewed_exceptions"] = {
        "admin_exemption": True,
        "review_team_ids": [73],
        "deploy_key_rulesets": {"11": UPDATED},
    }
    pin_policy(p, manifest, path)
    return setup


def pin_policy(p, manifest, path):
    manifest["policy_sha256"] = digest([p.data[CLASSIC], p.data[RULES], [p.data[RULESET]]])
    path.write_text(json.dumps(manifest))


@pytest.mark.parametrize("redacted", [False, True])
def test_reviewed_non_app_exceptions_allow_squash(setup, redacted):
    p, gh, snapshot, _, _ = reviewed_policy(setup)
    if redacted:
        del p.data[RULESET]["bypass_actors"]
    assert gh.merge_ready(snapshot)
    assert gh.merge(snapshot) == "req"
    assert p.writes == [(PULL + "/merge", {"sha": SHA, "merge_method": "squash"})]
    assert all(scope["permissions"]["administration"] == "read" for scope in p.token_scopes)


@pytest.mark.parametrize(
    "problem",
    [
        "no_opt_in",
        "unreviewed_admin",
        "unknown_exception",
        "other_team",
        "extra_team",
        "app",
        "user",
        "integration",
        "other_mode",
        "role_bypass",
        "can_bypass",
        "missing_capability",
        "hidden_changed",
        "hidden_unpinned",
        "hidden_unknown",
        "changed_date",
        "missing_teams",
        "missing_actors",
        "disabled_admin_changed",
        "bad_team_id",
        "wrong_ruleset_id",
        "review_lost",
        "failed_check",
        "drift",
    ],
)
def test_reviewed_exceptions_do_not_relax_other_controls(setup, problem):
    p, gh, snapshot, manifest, path = reviewed_policy(setup)
    exceptions = manifest["reviewed_exceptions"]
    bypass = p.data[CLASSIC]["required_pull_request_reviews"]["bypass_pull_request_allowances"]
    detail = p.data[RULESET]
    actor = detail["bypass_actors"][0]
    match problem:
        case "no_opt_in":
            del manifest["reviewed_exceptions"]
        case "unreviewed_admin":
            exceptions["admin_exemption"] = False
        case "unknown_exception":
            exceptions["apps"] = [9]
        case "other_team":
            bypass["teams"] = [{"id": 74}]
        case "extra_team":
            bypass["teams"].append({"id": 74})
        case "bad_team_id":
            exceptions["review_team_ids"] = [True]
            bypass["teams"] = [{"id": 1}]
        case "app":
            bypass["apps"] = [{"id": 9}]
        case "user":
            bypass["users"] = [{"id": 4}]
        case "integration":
            actor.update(actor_type="Integration", actor_id=9)
        case "role_bypass":
            actor.update(actor_type="RepositoryRole", actor_id=5)
        case "other_mode":
            actor["bypass_mode"] = "pull_request"
        case "can_bypass":
            detail["current_user_can_bypass"] = "always"
        case "missing_capability":
            del detail["current_user_can_bypass"]
        case "hidden_changed":
            del detail["bypass_actors"]
            detail["updated_at"] = "2026-02-01T00:00:00Z"
        case "hidden_unpinned":
            del detail["bypass_actors"]
            exceptions["deploy_key_rulesets"] = {}
        case "hidden_unknown":
            del detail["bypass_actors"]
            del detail["current_user_can_bypass"]
        case "changed_date":
            detail["updated_at"] = "2026-02-01T00:00:00Z"
        case "missing_teams":
            del bypass["teams"]
        case "missing_actors":
            detail["bypass_actors"] = None
        case "disabled_admin_changed":
            p.data[CLASSIC]["enforce_admins"]["enabled"] = True
        case "wrong_ruleset_id":
            exceptions["deploy_key_rulesets"] = {"12": UPDATED}
        case "review_lost":
            p.data[REVIEWS].append(review("DISMISSED"))
        case "failed_check":
            p.data[CHECKS]["check_runs"][0]["conclusion"] = "failure"
        case "drift":
            del detail["bypass_actors"]
            detail["name"] = "changed"
    # Even a fresh policy hash cannot approve a different class of bypass.
    if problem in {"drift", "hidden_changed", "hidden_unpinned", "hidden_unknown"}:
        path.write_text(json.dumps(manifest))
    else:
        pin_policy(p, manifest, path)
    with pytest.raises(Rejected):
        gh.merge(snapshot)
    assert not p.writes


def test_click_rechecks_app_bypass_after_offer(setup):
    p, gh, snapshot, _, _ = reviewed_policy(setup)
    assert gh.merge_ready(snapshot)
    p.data[RULESET]["current_user_can_bypass"] = "pull_requests_only"
    with pytest.raises(Rejected):
        gh.merge(snapshot)
    assert not p.writes


def test_reviewed_exceptions_still_require_every_ruleset_check(setup):
    p, gh, snapshot, manifest, path = reviewed_policy(setup)
    p.data[RULES][0]["parameters"]["required_status_checks"].append(
        {"context": "ownership", "integration_id": 42}
    )
    pin_policy(p, manifest, path)
    assert not gh.merge_ready(snapshot)
    manifest["checks"]["ownership"] = {"app_id": 42}
    path.write_text(json.dumps(manifest))
    assert not gh.merge_ready(snapshot)
    p.data[CHECKS]["check_runs"].append(dict(p.data[CHECKS]["check_runs"][0], name="ownership"))
    p.data[CHECKS]["total_count"] = 2
    assert gh.merge_ready(snapshot)
    assert not p.writes


@pytest.mark.parametrize(
    "problem",
    [
        None,
        "missing",
        "wrong_creator",
        "wrong_integration",
        "unbound",
        "human",
        "older_green",
        "unexpected_run",
        "missing_creator_pin",
        "missing_app_pin",
        "mixed_revisions",
    ],
)
def test_app_bound_commit_status(setup, problem):
    p, gh, snapshot, manifest, path = reviewed_policy(setup)
    required = {"context": "ownership", "integration_id": 42}
    p.data[RULES][0]["parameters"]["required_status_checks"].append(required)
    issuer = {"status_app_id": 42, "creator_id": 80}
    manifest["checks"]["ownership"] = issuer
    status = {"context": "ownership", "state": "success", "creator": {"type": "Bot", "id": 80}}
    p.data[STATUSES].append(status)
    match problem:
        case "missing":
            p.data[STATUSES].remove(status)
        case "wrong_creator":
            status["creator"]["id"] = 81
        case "wrong_integration":
            required["integration_id"] = 41
        case "unbound":
            required["integration_id"] = None
        case "human":
            status["creator"]["type"] = "User"
        case "older_green":
            p.data[STATUSES].insert(0, dict(status, state="failure"))
        case "unexpected_run":
            p.data[CHECKS]["check_runs"].append(
                dict(p.data[CHECKS]["check_runs"][0], name="ownership")
            )
            p.data[CHECKS]["total_count"] = 2
        case "missing_creator_pin":
            del issuer["creator_id"]
        case "missing_app_pin":
            del issuer["status_app_id"]
        case "mixed_revisions":
            p.data[STATUSES].remove(status)
            p.data[STATUSES.replace(MERGE, SHA)] = [status]
    pin_policy(p, manifest, path)
    if problem is None:
        assert gh.merge_ready(snapshot)
        assert gh.merge(snapshot) == "req"
        assert len(p.writes) == 1
    else:
        with pytest.raises(Rejected):
            gh.merge(snapshot)
        assert not p.writes


MEMBERSHIP = "/organizations/55/team/73/memberships/dev"


def unapproved(setup):
    p, gh, _, manifest, path = reviewed_policy(setup)
    p.data[""]["owner"] = {"id": 55, "type": "Organization"}
    p.pull["mergeable_state"] = "blocked"
    p.data[REVIEWS] = []
    p.data["/graphql"]["data"]["node"]["reviewDecision"] = "REVIEW_REQUIRED"
    p.data[MEMBERSHIP] = {"state": "active", "role": "member"}
    return p, gh, gh.snapshot(8), manifest, path


@pytest.mark.parametrize("actor", ["admin", "team"])
def test_green_bypass_is_only_a_link(setup, actor):
    p, gh, pr, _, _ = unapproved(setup)
    if actor == "admin":
        p.data[ACTOR]["permission"] = "admin"
    assert gh.github_ready(pr)
    assert (MEMBERSHIP in p.requests) == (actor == "team")
    if actor == "team":
        assert p.token_scopes[-1] == {"repository_ids": [5], "permissions": {"members": "read"}}
    assert not gh.merge_ready(pr)
    with pytest.raises(Rejected):
        gh.merge(pr)
    assert not p.writes


@pytest.mark.parametrize(
    "problem",
    [
        "pending",
        "not_member",
        "read_only",
        "different_user",
        "missing",
        "failed",
        "approval",
        "unknown",
        "changes",
        "approved_during_scan",
        "draft",
        "behind",
        "conflict",
        "policy_drift",
        "unreviewed_team",
        "queue",
        "stale",
        "other_ruleset_review",
        "no_admin_exemption",
    ],
)
def test_github_link_requires_green_unapproved_and_verified_bypass(setup, problem):
    import httpx

    p, gh, pr, manifest, path = unapproved(setup)
    node = p.data["/graphql"]["data"]["node"]
    match problem:
        case "pending":
            p.data[MEMBERSHIP]["state"] = "pending"
        case "not_member":
            p.data[MEMBERSHIP] = lambda _: httpx.Response(404)
        case "read_only":
            p.data[ACTOR]["permission"] = "read"
        case "different_user":
            p.data[ACTOR]["user"]["id"] = 44
        case "missing":
            p.data[STATUSES] = []
        case "failed":
            p.data[CHECKS]["check_runs"][0]["conclusion"] = "failure"
        case "approval":
            pr["approvals"] = 1
        case "unknown":
            pr["approvals"] = None
        case "changes":
            node["reviewDecision"] = "CHANGES_REQUESTED"
        case "approved_during_scan":
            p.data[REVIEWS] = [review("APPROVED")]
        case "draft":
            p.pull["draft"] = True
        case "behind":
            p.pull["mergeable_state"] = "behind"
        case "conflict":
            p.pull["mergeable"] = False
        case "policy_drift":
            p.data[CLASSIC]["extra"] = True
        case "unreviewed_team":
            manifest["reviewed_exceptions"]["review_team_ids"] = [999]
            path.write_text(json.dumps(manifest))
        case "queue":
            node["mergeQueue"] = {"id": "Q"}
        case "stale":
            node["headRefOid"] = "e" * 40
        case "other_ruleset_review":
            p.data[RULES].append(
                {
                    "type": "pull_request",
                    "ruleset_id": 11,
                    "parameters": {"required_approving_review_count": 1},
                }
            )
            pin_policy(p, manifest, path)
        case "no_admin_exemption":
            p.data[ACTOR]["permission"] = "admin"
            p.data[CLASSIC]["enforce_admins"]["enabled"] = True
            manifest["reviewed_exceptions"]["admin_exemption"] = False
            p.data[MEMBERSHIP] = lambda _: httpx.Response(404)
            pin_policy(p, manifest, path)
    assert not gh.github_ready(pr)
    assert not p.writes


def test_approved_admin_still_gets_normal_merge(setup):
    p, gh, pr, _, _ = reviewed_policy(setup)
    p.data[ACTOR]["permission"] = "admin"
    assert gh.merge_ready(pr)
    assert not gh.github_ready(pr)
    assert MEMBERSHIP not in p.requests


def test_denied_membership_never_creates_link_or_breaks_repository_token(setup):
    import httpx

    p, gh, pr, _, _ = unapproved(setup)
    p.data[MEMBERSHIP] = lambda _: httpx.Response(403)
    assert not gh.github_ready(pr)
    assert gh.snapshot(8)["author"] == "1"
    assert len(p.token_scopes) == 2
    assert "members" not in p.token_scopes[0]["permissions"]
    assert not p.writes
