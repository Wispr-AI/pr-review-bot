"""Render a complete DM from the executor's current, versioned projection."""

import re
from datetime import UTC, datetime
from html import escape
from typing import NamedTuple

HINT = "send to someone for review, or convert back to draft if it's not ready"


class Section(NamedTuple):
    heading: str
    button: str
    success: str
    hint: str = ""


# Insertion order is the presentation order. The same keys allowlist inbound actions.
SECTIONS = {
    "merge": Section("Ready to merge", "Merge PR", "Merged"),
    "draft": Section("Waiting for approval", "Convert to draft", "Converted to draft", HINT),
}
RESULTS = {
    "inactive": "Action unavailable",
    "retired": "No longer eligible",
    "pending": "Action pending",
    "uncertain": "Result unknown. Check GitHub before taking further action.",
    "changed": "State changed on GitHub. Actor unconfirmed.",
    "rejected": "Action declined",
    "expired": "Offer expired",
}


def _text(text: str) -> dict:
    return {"type": "plain_text", "text": text, "emoji": False}


def _detail(row: dict) -> str:
    if row["kind"] in ("merge", "github"):
        return f"`{row['head'][:8]}`"
    start = row["ready_since"]
    fallback = datetime.fromtimestamp(start, UTC).strftime("%Y-%m-%d %H:%M UTC")
    return f"Ready since <!date^{start}^{{date_short_pretty}} at {{time}}|{fallback}>"


def _row(row: dict, section: Section) -> tuple[dict, str]:
    number, url = row["number"], row["url"]
    if not re.fullmatch(r"https://github\.com/[\w.-]+/[\w.-]+/pull/[1-9][0-9]*", url) or (
        not url.endswith(f"/{number}") or len(url) > 200
    ):
        raise ValueError("Invalid pull request link")
    title = " ".join(row["title"].split()).replace("|", "｜")
    if len(title) > 100:
        title = title[:99] + "…"
    label = f"#{number} {escape(title, quote=False)}"
    line = f"<{url}|{label}> · {_detail(row)}"
    block = {"type": "section"}
    # A GitHub link has no executor offer. Retired links lose their button.
    if row["kind"] == "github" and row["status"] == "inactive" and not row["offer_id"]:
        result = "Merge on GitHub"
        block["accessory"] = {
            "type": "button",
            "action_id": "open_github",
            "url": url,
            "text": _text(result),
        }
    elif row["kind"] != "github" and row["status"] == "active" and row["offer_id"]:
        button = {
            "type": "button",
            "action_id": row["kind"],
            "value": row["offer_id"],
            "text": _text(section.button),
        }
        if row["kind"] == "draft":
            button["confirm"] = {
                "title": _text("Convert to draft?"),
                "text": _text(f"Convert pull request #{number} to draft?"),
                "confirm": _text("Convert to draft"),
                "deny": _text("Cancel"),
            }
        block["accessory"] = button
        result = section.button
    else:
        status = row["status"]
        if status == "active":
            status = "inactive"
        result = section.success if status == "succeeded" else RESULTS[status]
        line += f"\n*{result}*"
    block["text"] = {"type": "mrkdwn", "verbatim": True, "text": line}
    return block, f"#{number} {escape(title[:24], quote=False)} · {result}"


def render(rows: list[dict]) -> dict:
    if not 1 <= len(rows) <= 20 or any(
        r["kind"] not in SECTIONS and r["kind"] != "github" for r in rows
    ):
        raise ValueError("Invalid notification group")
    blocks, fallback = [], []
    for kind, section in SECTIONS.items():
        group = [
            r for r in rows if r["kind"] == kind or (kind == "merge" and r["kind"] == "github")
        ]
        if not group:
            continue
        heading = f"{section.heading} ({len(group)})"
        blocks.append({"type": "header", "text": _text(heading)})
        fallback.append(heading)
        if section.hint:
            blocks.append({"type": "context", "elements": [_text(section.hint)]})
            fallback.append(section.hint)
        for row in group:
            block, summary = _row(row, section)
            blocks.append(block)
            fallback.append(summary)
    return {"blocks": blocks, "text": "\n".join(fallback)}
