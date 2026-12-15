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

The expected SHA protects the head only. The target, approvals, policy and automation
can still change between validation and GitHub accepting the merge. Require reviewed
enforcement or explicit acceptance of those races and all downstream effects before
enabling this feature. Disabling a switch cannot cancel a dispatched operation.
