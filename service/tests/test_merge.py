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
