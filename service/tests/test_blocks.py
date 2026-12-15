import json

import pytest

from pr_review_bot_service.blocks import render


def row(number=1, **updates):
    return {
        "kind": "draft",
        "offer_id": f"offer-{number}",
        "number": number,
        "title": "Check <@U123> & <!channel> | link\nnext",
        "url": f"https://github.com/example/project/pull/{number}",
        "head": "1234567890" * 4,
        "ready_since": 1700000000,
        "status": "active",
        **updates,
    }


def test_grouped_reminder_uses_one_safe_link_and_an_individual_confirmation():
    message = render([row(), row(2)])
    blocks = message["blocks"]
    assert len(blocks) == 4
    assert "Waiting for approval" in blocks[0]["text"]["text"]
    assert "send to someone for review" in json.dumps(blocks[1])
    assert "Ready to merge" not in str(message)
    for index, block in enumerate(blocks[2:], start=1):
        link = block["text"]["text"]
        assert (
            f"<https://github.com/example/project/pull/{index}|#{index} Check &lt;@U123&gt;" in link
        )
        assert link.count("|") == 2  # One title and one localized date fallback.
        assert "<!date^1700000000^" in link
        button = block["accessory"]
        assert button["value"] == f"offer-{index}"
        assert button["text"]["text"] == "Convert to draft"
        assert f"#{index}" in button["confirm"]["text"]["text"]
    assert "<!channel>" not in message["text"]
    assert "#1" in message["text"] and "#2" in message["text"]


@pytest.mark.parametrize(
    "status", ["pending", "uncertain", "succeeded", "rejected", "retired", "expired", "inactive"]
)
def test_edit_keeps_unrelated_control(status):
    original = render([row(), row(2)])
    edited = render([row(status=status, offer_id=None), row(2)])
    assert "accessory" not in edited["blocks"][-2]
    assert edited["blocks"][-1] == original["blocks"][-1]
    assert "offer-1" not in str(edited)


def test_message_limits_and_no_arbitrary_links():
    message = render([row(i, title="🚀&" * 2000) for i in range(1, 21)])
    assert len(message["blocks"]) <= 50
    assert len(message["text"]) <= 4000
    assert all(len(block["text"]["text"]) <= 3000 for block in message["blocks"] if "text" in block)
    for rows in (
        [],
        [row()] * 21,
        [row(url="https://example.com/pull/1")],
        [row(url=row(2)["url"])],
        [row(kind="other")],
    ):
        with pytest.raises(ValueError):
            render(rows)


def test_mixed_sections_show_revision_before_waiting_rows():
    message = render([row(), row(2, kind="merge")])
    ready, merge, waiting, _, draft = message["blocks"]
    assert "Ready to merge" in ready["text"]["text"]
    assert "1234567" in merge["text"]["text"]
    assert merge["accessory"]["text"]["text"] == "Merge PR"
    assert "Waiting for approval" in waiting["text"]["text"]
    assert draft["accessory"]["value"] == "offer-1"


def test_missing_offer_never_exposes_a_button():
    message = render([row(offer_id=None)])
    assert "accessory" not in message["blocks"][-1]
    assert "<!channel>" not in str(message)


def test_max_group_leaves_room_for_the_interaction_envelope():
    rows = [row(i, title="🚀" * 100, offer_id="a" * 43) for i in range(1, 21)]
    assert len(json.dumps(render(rows))) < 56000
