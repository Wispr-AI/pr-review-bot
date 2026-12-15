# PR author reminders

This optional Linux service is independent of the TypeScript action and awards job.
It groups waiting PRs by author, links the title and asks for confirmation before
converting a selected PR to draft. A PR appears once after more than two continuous
hours without approval. Ordinary pushes do not restart the clock.

Use CPython 3.12. From this directory run `uv sync --locked`, `uv run --locked pytest`,
`uv run --locked ruff check .` and `uv build`. The tests use temporary SQLite files,
a local Unix socket and fake providers. No tokens are needed.

## Operator contract

Install the wheel and locked dependencies on a dedicated Linux host. Run
`python -m pr_review_bot_service ROLE --config PATH` under each service account.
Use separate non-root UIDs, an executor-owned setgid socket directory accessible
to the transport group, a private persistent executor volume and read-only
operator-managed JSON files. Restrict each UID to its own credentials and approved
egress. Neither UID should be able to read instance metadata. Socket Mode has no
public callback. Its receiver is trusted to attest user clicks.

Both configurations use `executor_uid`, `transport_uid`, `socket_path`, `switches_path`,
`team` (workspace ID), `app` (Slack app ID), and `bot_user` (bot user ID).
Keep all real mappings, tokens, credentials and deployment configuration private.

* `executor` requires `repository` (owner/name), `repo_id`, `app_id`, `installation_id`,
  `private_key_file`, `db_path`, `heartbeat_path`, `backup_path` and `authors`
  (decimal GitHub ID strings to unique Slack user IDs). Optionally set
  `approved_bot_ids` only for explicitly trusted reviewer IDs. Use a repository-scoped
  GitHub App outside bypass lists with pull request write access.
* `transport` requires `slack_app_token_file` and `slack_bot_token_file`. Verify
  Socket Mode and interactivity, app-level connections:write and bot chat:write,
  im:write and users:read. Avoid concurrent uncoordinated listeners for one app.

Start with a separate switches file containing an empty JSON object. Missing or
invalid switches disable effects. Set `author_cohort` to an approved list of GitHub
ID strings. Enable `notifications_enabled` and `reminders_enabled` for notification-only
use, then `draft_enabled` and `github_writes_enabled` for confirmed conversions.
Draft conversion has a residual race between the API read and write. Require explicit
acceptance before enabling it. Turn off writes to stop new mutations. In-flight
requests cannot be recalled. Restart after changing static identity configuration.

Run `init` once on a new volume with effects disabled. Run `backup` as the executor
user for a consistent snapshot. For `restore`, stop both processes, fence any other
writer, disable all effects and retain the old state and sidecars separately.
Restore invalidates offers and quarantines unfinished writes. Operators must resolve
uncertain deliveries against the provider before allowing another attempt. A timeout
never grants permission to write again. Retain the database across code rollbacks.

## Optional merge reminders

Only the executor accepts `merge_manifest_file`. Omitting it keeps the reminder-only
client and its narrow App grant. Setting it selects a client that also requests
Contents write and Checks, Commit statuses and Administration read. Review those
grants separately. Keep this file private and read-only. See the module docstring
in [merge.py](src/pr_review_bot_service/merge.py) for the required policy, check
issuers, automation inventory, approved effects, paths and digest formats.

Set `merge_enabled` only for an approved cohort and manifest. An eligible head
appears in a fresh grouped DM on discovery and every two hours from the last
confirmed post. Only the latest offer is valid. The Merge PR button also requires
`github_writes_enabled`. A click authorizes one direct squash of the indicated
head. A new revision requires new consent. Queues, stacks, unknown restrictions,
incomplete evidence and changes to trusted automation withhold the offer.

Approved, eligible PRs always use **Merge PR**, including those owned by admins
or members of a review bypass team. With zero approvals and green required
checks, **Merge on GitHub** appears in the same section only if the author has
a verified classic review exemption. It opens the PR. No offer is created,
and the Slack interaction is acknowledged locally. Independent review rules,
ownership checks and the remaining policy gates still apply. GitHub evaluates
the author's permissions again when they merge.

For team exemptions the executor uses a separate installation token requesting
only organization Members read to [check active membership](https://docs.github.com/en/rest/teams/members#get-team-membership-for-a-user)
by organization ID, pinned team ID and the author's verified login. Review
that organization-wide grant separately. Without access the bot cannot infer
team bypass. Repository admins with a reviewed admin exemption do not need
that lookup. No user token or App bypass is required.

The expected SHA protects the head only. The target, approvals, policy and automation
can still change between validation and GitHub accepting the merge. Require reviewed
enforcement or explicit acceptance of those races and all downstream effects before
enabling this feature. Disabling a switch cannot cancel a dispatched operation.

### Required check publishers

For each name in `checks`, pin `app_id` for a check run or `creator_id`
for a commit status. Providing both requires both results. If the branch
requires a particular App but the App publishes a commit status, use
`{"status_app_id": 42, "creator_id": 80}` (example IDs). The first ID must
match the branch rule's integration. The newest status must come from the
specified Bot account and succeed. The status API does not expose an App ID,
so independently verify the App-to-Bot mapping before approval. A same-name
check run cannot satisfy this status requirement.

### Reviewed branch exceptions

By default the executor requires admin enforcement and empty bypass lists.
A private merge manifest can pin existing non-App exceptions with all three
fields below. The IDs and timestamp are examples.

```json
{
  "reviewed_exceptions": {
    "admin_exemption": true,
    "review_team_ids": [73],
    "deploy_key_rulesets": {"11": "2026-01-01T00:00:00Z"}
  }
}
```

Match the admin exemption and exact set of classic review teams. Users and
Apps cannot be exempted. Each listed ruleset permits only the single always-on
deploy-key entry with a null actor ID. Every effective ruleset must report
`current_user_can_bypass` as `never` for the installation.

Calculate `policy_sha256` from independently reviewed, complete protection
and ruleset responses as described in [merge.py](src/pr_review_bot_service/merge.py).
[GitHub can omit bypass actors for a read-only caller](https://docs.github.com/en/rest/repos/rules#get-a-repository-ruleset).
Only for a listed deploy-key exception, the executor uses the reviewed entry
for the fingerprint when the field is absent. This relies on GitHub updating
`updated_at` on changes. The revision, caller status and remaining policy must
match. A visible list must match exactly. Test the installation's actual view
before enabling merge. Keep Administration read-only and re-review drift
instead of automatically updating the manifest.

For a bot merge the exceptions never substitute for approval, required checks,
ownership checks, author authorization or fresh consent for the displayed revision.
