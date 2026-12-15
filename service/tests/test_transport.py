import json
from threading import Event
from unittest.mock import Mock

import pytest
from slack_sdk.errors import SlackApiError

from pr_review_bot_service import transport

CONFIG = {"team": "T1", "app": "A1", "bot_user": "U2"}
MEMBER = {
    "team_id": "T1",
    "id": "U1",
    "deleted": False,
    "is_restricted": False,
    "is_ultra_restricted": False,
    "is_bot": False,
}
ROW = {
    "number": 7,
    "kind": "draft",
    "offer_id": "opaque",
    "status": "active",
    "title": "Update README",
    "ready_since": 1700000000,
    "head": "a" * 40,
    "url": "https://github.com/example/project/pull/7",
}
JOB = {"id": "m", "version": 1, "channel": "D1", "ts": None, "user": "U1", "rows": [ROW]}


def envelope():
    return {
        "type": "interactive",
        "envelope_id": "e1",
        "payload": {
            "type": "block_actions",
            "api_app_id": "A1",
            "team": {"id": "T1"},
            "user": {"id": "U1", "team_id": "T1"},
            "container": {"type": "message", "channel_id": "D1", "message_ts": "12.3"},
            "channel": {"id": "D1"},
            "message": {"ts": "12.3"},
            "actions": [{"type": "button", "action_id": "draft", "value": "opaque"}],
        },
    }


@pytest.fixture()
def bridge():
    web = Mock()
    web.users_info.return_value = {"user": MEMBER}
    web.conversations_open.return_value = {"channel": {"id": "D1", "is_im": True, "user": "U1"}}
    web.chat_postMessage.return_value = web.chat_update.return_value = {
        "channel": "D1",
        "ts": "12.3",
    }
    bridge = transport.Transport(CONFIG, web, Mock(), Event())
    bridge.verified.set()
    return bridge


@pytest.mark.parametrize("status", ["accepted", "duplicate", "refused", "unknown"])
def test_ack_follows_durable_admission_and_never_calls_slack_web_api(bridge, status):
    client = Mock()

    def admit(method, body):
        client.send_socket_mode_response.assert_not_called()
        assert method == "admit_action"
        assert body == {
            "offer_id": "opaque",
            "envelope_id": "e1",
            "team": "T1",
            "user": "U1",
            "app": "A1",
            "kind": "draft",
            "channel": "D1",
            "ts": "12.3",
        }
        return {"status": status}

    bridge.call.side_effect = admit
    bridge.receive(client, envelope(), json.dumps(envelope()))
    bridge.call.assert_called_once()
    assert not bridge.web.mock_calls
    if status == "unknown":
        client.send_socket_mode_response.assert_not_called()
    else:
        client.send_socket_mode_response.assert_called_once_with({"envelope_id": "e1"})


def test_timeout_does_not_ack_or_reveal_request(bridge):
    client = Mock()
    bridge.call.side_effect = TimeoutError()
    bridge.receive(client, envelope(), "{}")
    client.send_socket_mode_response.assert_not_called()


@pytest.mark.parametrize(
    "changes",
    [
        {"api_app_id": "A2"},
        {"team": {"id": "T2"}},
        {"user": {"id": "U1", "team_id": "T2"}},
        {"channel": {"id": "C1"}},
        {"message": {"ts": "12.4"}},
        {"actions": [{}, {}]},
        {"actions": [{"type": "button", "action_id": "other", "value": "opaque"}]},
        {"actions": None},
    ],
)
def test_untrusted_clicks_never_reach_admission(bridge, changes):
    request = envelope()
    request["payload"].update(changes)
    bridge.receive(Mock(), request, json.dumps(request))
    bridge.call.assert_not_called()


def test_oversize_wrong_socket_or_stopping(bridge):
    bridge.receive(Mock(), envelope(), "a" * 65537)
    bridge.receive(Mock(), {"type": "hello", "connection_info": {"app_id": "other"}}, "{}")
    bridge.receive(Mock(), envelope(), "{}")
    bridge.call.assert_not_called()
    assert not bridge.verified.is_set()


def deliver(bridge, **changes):
    bridge.call.reset_mock()
    bridge.call.return_value = JOB | changes
    bridge.call.side_effect = lambda op, data: (
        {"valid": True} if op == "validate_notification" else bridge.call.return_value
    )
    bridge.step()
    method, result = bridge.call.call_args.args
    assert method == "complete_notification"
    assert result["id"] == "m" and result["version"] == 1
    return result


def test_open_is_persisted_before_fresh_claim_and_post(bridge):
    opened = deliver(bridge, channel=None)
    assert opened["result"] == "opened" and opened["channel"] == "D1" and opened["ts"] is None
    bridge.web.chat_postMessage.assert_not_called()
    result = deliver(bridge)
    assert result["result"] == "sent" and result["ts"] == "12.3"
    bridge.web.chat_postMessage.assert_called_once()
    assert bridge.web.users_info.call_count == 2
    assert deliver(bridge, ts="12.3")["result"] == "retry"
    bridge.web.chat_update.assert_not_called()


def test_edit_uses_original_dm_and_ts(bridge):
    assert deliver(bridge, ts="12.3")["result"] == "sent"
    assert bridge.web.chat_update.call_args.kwargs["ts"] == "12.3"
    bridge.web.chat_postMessage.assert_not_called()


@pytest.mark.parametrize(
    "change",
    [
        {"is_bot": True},
        {"deleted": True},
        {"is_restricted": True},
        {"is_ultra_restricted": True},
        {"team_id": "T2"},
        {"id": "U2"},
        {"is_stranger": True},
        {"deleted": None},
    ],
)
def test_bad_identity_blocks_delivery_and_action(bridge, change):
    bridge.web.users_info.return_value = {"user": MEMBER | change}
    assert deliver(bridge)["result"] == "refused"
    bridge.web.chat_postMessage.assert_not_called()
    bridge.call.return_value = {"verify_user": "U1", "nonce": "n"}
    bridge.step()
    bridge.call.assert_called_with("verify_user", {"user": "U1", "nonce": "n", "active": False})


def test_active_user_verified_again_for_action(bridge):
    bridge.call.return_value = {"verify_user": "U1", "nonce": "n"}
    bridge.step()
    bridge.call.assert_called_with("verify_user", {"user": "U1", "nonce": "n", "active": True})


def test_non_dm_and_slack_connect_are_refused(bridge):
    for change in ({"is_im": False}, {"is_ext_shared": True}, {"user": "U2"}, {"id": "G1"}):
        bridge.web.conversations_open.return_value = {
            "channel": {"id": "D1", "is_im": True, "user": "U1", **change}
        }
        assert deliver(bridge, channel=None)["result"] == "refused"
    bridge.web.chat_postMessage.assert_not_called()


def test_writes_are_never_retried_on_uncertainty(bridge):
    bridge.web.chat_postMessage.side_effect = TimeoutError()
    assert deliver(bridge)["result"] == "uncertain"
    bridge.web.chat_postMessage.assert_called_once()


def test_unexpected_response_cannot_activate_offer(bridge):
    bridge.web.chat_postMessage.return_value = {"channel": "D2", "ts": "12.3"}
    assert deliver(bridge)["result"] == "uncertain"


def test_provider_rate_limit_defers_without_holding_claim(bridge):
    response = Mock(status_code=429, headers={"Retry-After": "37"})
    bridge.web.chat_postMessage.side_effect = SlackApiError("rate limit", response)
    result = deliver(bridge)
    assert result["result"] == "retry" and result["retry_after"] == 37
    assert bridge.throttles == 1
    assert deliver(bridge, channel="D2")["result"] == "retry"
    bridge.web.chat_postMessage.assert_called_once()


def test_global_throttle_still_allows_verification(bridge):
    for index in range(10):
        channel = f"D{index}"
        bridge.web.chat_postMessage.return_value = {"channel": channel, "ts": "12.3"}
        assert deliver(bridge, channel=channel)["result"] == "sent"
    assert deliver(bridge, channel="D10")["result"] == "retry"
    test_active_user_verified_again_for_action(bridge)


def test_run_pins_identity_and_disables_sdk_retries(monkeypatch, tmp_path):
    stop, web, socket = Event(), Mock(), Mock()
    web.auth_test.return_value = {"team_id": "T1", "bot_id": "B1", "user_id": "U2"}
    web.bots_info.return_value = {"bot": {"app_id": "A1"}}
    factory = Mock(return_value=web)
    monkeypatch.setattr(transport, "WebClient", factory)
    monkeypatch.setattr(transport, "SocketModeClient", Mock(return_value=socket))
    socket.message_listeners = []

    def connect():
        socket.message_listeners[0](
            socket, {"type": "hello", "connection_info": {"app_id": "A1"}}, "{}"
        )

    socket.connect.side_effect = connect
    socket.is_connected.return_value = True
    token = tmp_path / "token"
    token.write_text("test")
    config = CONFIG | {"slack_bot_token_file": token, "slack_app_token_file": token}
    health = []

    def call(method, data):
        if method == "health":
            health.append(data["connected"])
            stop.set()
        return {}

    transport.run(config, call, stop)
    assert health == [True, False]
    assert factory.call_args.kwargs["retry_handlers"] == []
    socket.close.assert_called_once()
    web.auth_test.return_value["team_id"] = "T2"
    with pytest.raises(RuntimeError):
        transport.run(config, call, Event())
    socket.connect.assert_called_once()


def test_failed_identity_read_cannot_authorize_a_click(bridge):
    bridge.web.users_info.side_effect = TimeoutError()
    bridge.call.return_value = {"verify_user": "U1", "nonce": "n"}
    bridge.step()
    bridge.call.assert_called_with("verify_user", {"user": "U1", "nonce": "n", "active": False})


def test_rate_limit_on_identity_check_blocks_further_lookups(bridge):
    response = Mock(status_code=429, headers={"retry-after": "37"})
    bridge.web.users_info.side_effect = SlackApiError("rate limit", response)
    assert deliver(bridge)["result"] == "retry"
    bridge.call.return_value = {"verify_user": "U1", "nonce": "n"}
    bridge.step()
    bridge.call.assert_called_with("verify_user", {"user": "U1", "nonce": "n", "active": False})
    bridge.web.users_info.assert_called_once()


def test_does_not_expose_nonmatching_app_messages(bridge):
    request = envelope()
    request["payload"]["message"]["app_id"] = "A2"
    bridge.receive(Mock(), request, json.dumps(request))
    bridge.call.assert_not_called()


def test_correlation_metadata_contains_only_the_message_id(bridge):
    for ts, method in ((None, bridge.web.chat_postMessage), ("12.3", bridge.web.chat_update)):
        bridge.channels.clear()
        assert deliver(bridge, ts=ts)["result"] == "sent"
        assert method.call_args.kwargs["metadata"] == {
            "event_type": "pr_notification",
            "event_payload": {"message_id": JOB["id"]},
        }


def test_installed_sdk_forwards_proxy_and_dispatches_before_ack(monkeypatch, tmp_path):
    # Exercise actual SDK initialization and dispatch, replacing only network operations.
    proxy = "http://proxy.example:8080"
    monkeypatch.setenv("HTTPS_PROXY", proxy)
    token = tmp_path / "test-token"
    token.write_text("test")
    config = CONFIG | {"slack_bot_token_file": token, "slack_app_token_file": token}
    stop = Event()
    order = []

    def auth(web):
        assert web.proxy == proxy
        assert web.retry_handlers == []
        return {"team_id": "T1", "bot_id": "B1", "user_id": "U2"}

    def connect(socket):
        assert socket.proxy == proxy
        hello = {"type": "hello", "connection_info": {"app_id": "A1"}}
        socket.run_message_listeners(hello, json.dumps(hello))
        socket.run_message_listeners(envelope(), json.dumps(envelope()))
        stop.set()

    def call(method, data):
        if method == "admit_action":
            order.append("admitted")
            return {"status": "accepted"}
        return {}

    monkeypatch.setattr(transport.WebClient, "auth_test", auth)
    monkeypatch.setattr(
        transport.WebClient, "bots_info", lambda self, bot: {"bot": {"app_id": "A1"}}
    )
    monkeypatch.setattr(transport.SocketModeClient, "connect", connect)
    monkeypatch.setattr(
        transport.SocketModeClient, "send_message", lambda self, raw: order.append(json.loads(raw))
    )
    transport.run(config, call, stop)
    assert order == ["admitted", {"envelope_id": "e1"}]


def test_gate_change_after_membership_check_blocks_post(bridge):
    bridge.call.side_effect = [JOB, {}, {}]
    bridge.step()
    bridge.web.chat_postMessage.assert_not_called()
    assert bridge.call.call_args.args[1]["result"] == "retry"


def test_github_link_acknowledges_without_admitting_an_action(bridge):
    client = Mock()
    event = envelope()
    event["payload"]["actions"] = [
        {"type": "button", "action_id": "open_github", "url": ROW["url"]}
    ]
    bridge.receive(client, event, json.dumps(event))
    client.send_socket_mode_response.assert_called_once_with({"envelope_id": "e1"})
    bridge.call.assert_not_called()
    assert not bridge.web.mock_calls
