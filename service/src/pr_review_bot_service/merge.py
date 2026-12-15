"""Opt-in direct squash support.

The private merge_manifest_file is a reviewed JSON object. Pin repo_id, base,
author_ids (decimal strings), expires_at (Unix seconds), races_accepted (true)
and effects (nonempty list including unfiltered automation). allowed_paths and
trusted_paths are exact paths or slash-terminated directory prefixes. Include
.github/ and all dependent automation/config in trusted_paths. These are never
admissible changes. checks maps required names to positive integer app_id
(check run), creator_id (legacy status), or both. Pair status_app_id with
creator_id for a legacy Bot status bound to a specific integration in policy.
Include ownership checks.

Digests use compact, sorted-key JSON and SHA-256. trusted_sha256 covers sorted
[path, mode, sha] entries for all matching non-tree objects at the target.
policy_sha256 covers the array [classic protection, effective branch rules,
applicable ruleset details in numeric ID order]. Review the evidence externally
before pinning. Missing policy or unsupported restrictions withhold merge.
"""

import json
import re
import time
from hashlib import sha256
from pathlib import Path
from typing import ClassVar
from urllib.parse import quote

import jwt

from .github import BudgetExceeded, GitHub, GitHubError, Rejected, _id, effective_reviewers


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _matches(path, patterns):
    return any(path == p or (p.endswith("/") and path.startswith(p)) for p in patterns)


def _strings(value):
    return (
        isinstance(value, list) and value and all(isinstance(s, str) and s.strip() for s in value)
    )


def _required_checks(classic, rules, approved):
    # Unknown rule kinds (including queues, restricted updates and stack
    # requirements) require a new review and implementation, even if pinned.
    required = classic.get("required_status_checks") or {}
    contexts = set(required.get("contexts", []))
    sources = [(r["context"], r["app_id"]) for r in required.get("checks", [])]
    for rule in rules:
        kind = rule["type"]
        if kind == "required_status_checks":
            for check in rule["parameters"]["required_status_checks"]:
                sources.append((check["context"], check.get("integration_id")))
        elif kind == "pull_request":
            if "squash" not in rule["parameters"].get("allowed_merge_methods", ["squash"]):
                return False
        elif kind not in {"deletion", "non_fast_forward", "required_linear_history", "creation"}:
            return False
    bound = set()
    for name, source in sources:
        contexts.add(name)
        if name not in approved:
            return False
        if source not in (None, -1):
            expected = approved[name]
            if expected.get("app_id", expected.get("status_app_id")) != source:
                return False
            bound.add(name)
    return (
        bool(approved)
        and contexts.issubset(approved)
        and all("status_app_id" not in spec or name in bound for name, spec in approved.items())
    )


def _passing(sha, runs, statuses, checks):
    # REST lists newest statuses first. Do not substitute an older green result.
    newest = {}
    for row in statuses:
        newest.setdefault(row["context"], row)
    for name, expected in checks.items():
        # A legacy status exposes its creator, not an App ID. _required_checks
        # verifies its integration binding separately against branch policy.
        if "status_app_id" in expected:
            if expected.keys() != {"status_app_id", "creator_id"}:
                return False
        elif not expected or not expected.keys() <= {"app_id", "creator_id"}:
            return False
        if not all(type(v) is int and v > 0 for v in expected.values()):
            return False
        matching = [run for run in runs if run["name"] == name]
        status = newest.get(name)
        if bool(matching) != ("app_id" in expected) or (status is not None) != (
            "creator_id" in expected
        ):
            return False
        if status and (
            status["state"] != "success"
            or status["creator"]["id"] != expected["creator_id"]
            or ("status_app_id" in expected and status["creator"].get("type") != "Bot")
        ):
            return False
        for run in matching:
            if (
                run["head_sha"] != sha
                or run["app"]["id"] != expected["app_id"]
                or run["status"] != "completed"
                or run["conclusion"] not in ("success", "neutral", "skipped")
            ):
                return False
    return True


def _policy_matches(classic, rules, details, manifest):
    enforced = classic["enforce_admins"]["enabled"]
    reviews = classic.get("required_pull_request_reviews") or {}
    bypass = reviews.get("bypass_pull_request_allowances") or {}
    if "reviewed_exceptions" not in manifest:
        if (
            enforced is not True
            or any(bypass.values())
            or any(d["bypass_actors"] != [] for d in details)
        ):
            return False
        return _digest([classic, rules, details]) == manifest["policy_sha256"]

    exceptions = manifest["reviewed_exceptions"]
    if not isinstance(exceptions, dict) or exceptions.keys() != {
        "admin_exemption",
        "review_team_ids",
        "deploy_key_rulesets",
    }:
        return False
    teams = exceptions["review_team_ids"]
    deploy_key_rulesets = exceptions["deploy_key_rulesets"]
    if (
        type(enforced) is not bool
        or type(exceptions["admin_exemption"]) is not bool
        or exceptions["admin_exemption"] == enforced
        or not isinstance(teams, list)
        or not all(type(t) is int and t > 0 for t in teams)
        or not isinstance(deploy_key_rulesets, dict)
        or bypass.keys() != {"users", "teams", "apps"}
        or bypass["users"] != []
        or bypass["apps"] != []
        or sorted(team["id"] for team in bypass["teams"]) != sorted(teams)
    ):
        return False

    # The App must independently report no bypass on every effective ruleset.
    # An admin reviews the complete response. A read-only token may omit the
    # actor list, so bind that one field to the reviewed ruleset revision and
    # still check the full privileged digest, including the expected actor.
    evidence = []
    seen = set()
    for detail in details:
        if detail.get("current_user_can_bypass") != "never":
            return False
        key = str(detail["id"])
        if key in deploy_key_rulesets:
            seen.add(key)
            revision = deploy_key_rulesets[key]
            if (
                not isinstance(revision, str)
                or not revision
                or detail.get("updated_at") != revision
            ):
                return False
            expected = [{"actor_type": "DeployKey", "actor_id": None, "bypass_mode": "always"}]
            if "bypass_actors" not in detail:
                detail = dict(detail, bypass_actors=expected)
        else:
            expected = []
        if detail.get("bypass_actors") != expected:
            return False
        evidence.append(detail)
    return (
        seen == deploy_key_rulesets.keys()
        and _digest([classic, rules, evidence]) == manifest["policy_sha256"]
    )


class MergeGitHub(GitHub):
    permissions: ClassVar = {
        **GitHub.permissions,
        "contents": "write",
        "checks": "read",
        "statuses": "read",
        "administration": "read",
    }

    def _permission(self, user):
        login = quote(user["login"], safe="")
        data = self._read(f"/collaborators/{login}/permission")
        if _id(data["user"]["id"]) != _id(user["id"]):
            return None
        return data["permission"]

    def _author_bypass(self, repo, user, permission, exceptions):
        if permission == "admin" and exceptions.get("admin_exemption") is True:
            return True
        teams = exceptions.get("review_team_ids", [])
        if not teams or repo["owner"]["type"] != "Organization":
            return False
        org = _id(repo["owner"]["id"])
        login = quote(user["login"], safe="")
        access = self._token(members=True)
        if not access:
            return False
        for team in teams:
            response = self._request(
                "GET",
                f"/organizations/{org}/team/{_id(team)}/memberships/{login}",
                access,
            )
            if response.status_code in (403, 404):
                continue
            if response.status_code != 200:
                raise GitHubError("team membership unavailable")
            if response.json()["state"] == "active":
                return True
        return False

    def _policy(self, pull, manifest, repo, *, link_only):
        branch = quote(manifest["base"], safe="")
        classic = self._read(f"/branches/{branch}/protection")
        rules = list(self._pages(f"/rules/branches/{branch}"))
        details = []
        for ident in sorted({r["ruleset_id"] for r in rules}):
            detail = self._read(f"/rulesets/{_id(ident)}", includes_parents="true")
            if detail["id"] != ident or detail["enforcement"] != "active":
                return False
            details.append(detail)
        if (
            not _policy_matches(classic, rules, details, manifest)
            or classic.get("lock_branch", {}).get("enabled")
            or not _required_checks(classic, rules, manifest["checks"])
        ):
            return False
        restrictions = classic.get("restrictions")
        if restrictions is not None and (
            pull["user"]["id"] not in [u["id"] for u in restrictions["users"]]
            or int(self.config["app_id"]) not in [a["id"] for a in restrictions["apps"]]
        ):
            return False
        permission = self._permission(pull["user"])
        if permission not in ("write", "admin", "maintain"):
            return False
        if not link_only:
            return True
        # The author's classic review exemption cannot waive independent rules.
        reviews = classic.get("required_pull_request_reviews") or {}
        if (
            not reviews.get("required_approving_review_count")
            or classic.get("required_conversation_resolution", {}).get("enabled")
            or any(
                rule["type"] == "pull_request"
                and (
                    rule["parameters"]["required_approving_review_count"] != 0
                    or rule["parameters"].get("require_code_owner_review")
                    or rule["parameters"].get("require_last_push_approval")
                    or rule["parameters"].get("required_review_thread_resolution")
                )
                for rule in rules
            )
        ):
            return False
        return self._author_bypass(
            repo, pull["user"], permission, manifest.get("reviewed_exceptions", {})
        )

    def _covered(self, pull, manifest):
        allowed, trusted = manifest["allowed_paths"], manifest["trusted_paths"]
        if not _strings(allowed) or not _strings(trusted) or ".github/" not in trusted:
            return False
        seen = set()
        for row in self._pages(f"/pulls/{pull['number']}/files"):
            if row["status"] not in {
                "added",
                "modified",
                "removed",
                "renamed",
                "changed",
                "copied",
            }:
                return False
            paths = [row["filename"]]
            if row["status"] in {"renamed", "copied"} or "previous_filename" in row:
                paths.append(row["previous_filename"])
            for path in paths:
                if not path or _matches(path, trusted) or not _matches(path, allowed):
                    return False
            seen.add(row["filename"])
        if not seen or len(seen) != pull["changed_files"]:
            return False

        # A base-side rename can move an apparently allowed PR edit into a
        # protected location. Inspect the actual merge result as well as PR files.
        def entries(sha):
            tree = self._read(f"/git/trees/{sha}", recursive="1")
            if tree["truncated"] is not False:
                raise GitHubError("incomplete tree")
            return {e["path"]: (e["mode"], e["sha"]) for e in tree["tree"] if e["type"] != "tree"}

        base = entries(pull["base"]["sha"])
        candidate = entries(pull["merge_commit_sha"])
        changed = {p for p in base.keys() | candidate.keys() if base.get(p) != candidate.get(p)}
        if not changed or any(_matches(p, trusted) or not _matches(p, allowed) for p in changed):
            return False
        inventory = sorted([p, *entry] for p, entry in base.items() if _matches(p, trusted))
        return bool(inventory) and _digest(inventory) == manifest["trusted_sha256"]

    def _checks(self, pull, manifest):
        candidate = pull["merge_commit_sha"]
        head = pull["head"]["sha"]
        commit = self._read(f"/git/commits/{candidate}")
        if commit["sha"] != candidate or [p["sha"] for p in commit["parents"]] != [
            pull["base"]["sha"],
            head,
        ]:
            return False
        for sha in (candidate, head):
            runs = list(
                self._pages(f"/commits/{sha}/check-runs", key="check_runs", filter="latest")
            )
            statuses = list(self._pages(f"/commits/{sha}/statuses"))
            if runs or statuses:
                return _passing(sha, runs, statuses, manifest["checks"])
        return False

    def _direct(self, pull, *, link_only):
        query = """query($id: ID!) {
          node(id: $id) { ... on PullRequest {
            id headRefOid baseRefOid reviewDecision stack { id } mergeQueue { id }
          } }
          rateLimit { remaining }
        }"""
        response = self._request(
            "POST",
            "/graphql",
            self._token(),
            json={"query": query, "variables": {"id": pull["node_id"]}},
        )
        if response.status_code != 200:
            raise GitHubError("queue and stack evidence unavailable")
        payload = response.json()
        if payload.get("errors") or payload["data"]["rateLimit"]["remaining"] <= 0:
            raise GitHubError("incomplete GraphQL evidence")
        node = payload["data"]["node"]
        return (
            node["id"] == pull["node_id"]
            and node["headRefOid"] == pull["head"]["sha"]
            and node["baseRefOid"] == pull["base"]["sha"]
            and node["stack"] is None
            and node["mergeQueue"] is None
            and node["reviewDecision"]
            in ((None, "REVIEW_REQUIRED") if link_only else (None, "APPROVED"))
        )

    def _review_matches(self, snapshot, *, link_only):
        reviews = self._pages(f"/pulls/{snapshot['number']}/reviews")
        reviewers = effective_reviewers(
            reviews, snapshot["author"], self.config.get("approved_bot_ids", [])
        )
        if link_only:
            return reviewers == {}
        return bool(reviewers) and any(
            user["type"] == "Bot" or self._permission(user) in ("write", "admin", "maintain")
            for user in reviewers.values()
        )

    @staticmethod
    def _matches_pull(pull, snapshot, *, link_only):
        return (
            pull["state"] == "open"
            and pull["draft"] is False
            and pull["auto_merge"] is None
            and pull["mergeable"] is True
            and (
                pull["mergeable_state"] == "clean"
                or (link_only and pull["mergeable_state"] == "blocked")
            )
            and _id(pull["user"]["id"]) == snapshot["author"]
            and pull["node_id"] == snapshot["node_id"]
            and pull["head"]["sha"] == snapshot["head"]
            and pull["base"]["ref"] == snapshot["base"]
            and all(
                re.fullmatch("[0-9a-f]{40}", sha)
                for sha in (pull["head"]["sha"], pull["base"]["sha"], pull["merge_commit_sha"])
            )
        )

    def _prove(self, snapshot, *, link_only):
        path = Path(self.config["merge_manifest_file"])
        manifest = json.loads(path.read_text())
        if (
            manifest["repo_id"] != self.config["repo_id"]
            or manifest["base"] != snapshot["base"]
            or not _strings(manifest["author_ids"])
            or snapshot["author"] not in manifest["author_ids"]
            or manifest["races_accepted"] is not True
            or not _strings(manifest["effects"])
            or manifest["expires_at"] <= time.time()
        ):
            return False
        pull = self._pull(snapshot["number"])
        if not self._matches_pull(pull, snapshot, link_only=link_only):
            return False
        repo = self._read("")
        if (
            repo["allow_squash_merge"] is not True
            or _id(repo["id"]) != manifest["repo_id"]
            or not self._policy(pull, manifest, repo, link_only=link_only)
            or not self._covered(pull, manifest)
            or not self._checks(pull, manifest)
            or not self._review_matches(snapshot, link_only=link_only)
            or not self._direct(pull, link_only=link_only)
        ):
            return False
        # The merge endpoint atomically binds only the head. Restrict the
        # remaining races operationally and recheck mutable inputs last.
        final = self._pull(snapshot["number"])
        return (
            self._matches_pull(final, snapshot, link_only=link_only)
            and final["user"]["login"] == pull["user"]["login"]
            and final["base"]["sha"] == pull["base"]["sha"]
            and final["merge_commit_sha"] == pull["merge_commit_sha"]
            and json.loads(path.read_text()) == manifest
            and manifest["expires_at"] > time.time()
        )

    def github_ready(self, snapshot):
        # Link only. Never use this result for write authorization.
        if not snapshot["open"] or snapshot["draft"] or snapshot["approvals"] != 0:
            return False
        return self._ready(snapshot, link_only=True)

    def merge_ready(self, snapshot):
        if not snapshot["open"] or snapshot["draft"] or not snapshot["approvals"]:
            return False
        return self._ready(snapshot, link_only=False)

    def _ready(self, snapshot, *, link_only):
        try:
            return self._prove(snapshot, link_only=link_only)
        except BudgetExceeded:
            raise
        except (
            GitHubError,
            OSError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            jwt.PyJWTError,
        ):
            raise GitHubError("merge evidence unavailable") from None

    def merge(self, snapshot):
        try:
            eligible = self.merge_ready(snapshot)
        except GitHubError:
            raise Rejected("merge evidence unavailable") from None
        if not eligible:
            raise Rejected("merge no longer eligible")
        payload, request_id = self._write(
            "PUT",
            f"/repos/{self.repo}/pulls/{snapshot['number']}/merge",
            {"merge_method": "squash", "sha": snapshot["head"]},
            snapshot,
            "merge_enabled",
        )
        if payload.get("merged") is not True or not payload.get("sha"):
            raise GitHubError("merge unconfirmed")
        return request_id
