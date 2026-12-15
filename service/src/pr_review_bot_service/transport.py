"""Slack-only process. Socket workers admit clicks, one worker drains the outbox."""

import logging
import math
import re
import time
from collections import deque
from collections.abc import Callable
from http.client import HTTPException
from pathlib import Path
from threading import Event

from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError, SlackClientError
from slack_sdk.socket_mode import SocketModeClient

from .blocks import SECTIONS, render

Call = Callable[[str, dict], dict]
PROVIDER_ERRORS = (
    SlackClientError,
    OSError,
    HTTPException,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
)


def _retry_after(error: SlackApiError) -> int:
    headers = error.response.headers
    value = headers.get("Retry-After") or headers.get("retry-after")
    return max(1, int(value)) if str(value).isdecimal() else 60


def _click(config: dict, event: dict) -> dict | None:
    payload = event["payload"]
    (action,) = payload["actions"]
    container = payload["container"]
    data = {
        "envelope_id": event["envelope_id"],
        "kind": action["action_id"],
        "app": payload["api_app_id"],
        "team": payload["team"]["id"],
        "user": payload["user"]["id"],
        "channel": container["channel_id"],
        "ts": container["message_ts"],
    }
    if data["kind"] != "open_github":
        data["offer_id"] = action["value"]
    if (
        all(isinstance(v, str) and 0 < len(v) <= 255 for v in data.values())
        and payload["type"] == "block_actions"
        and action["type"] == "button"
        and (data["kind"] in SECTIONS or data["kind"] == "open_github")
        and data["app"] == config["app"]
        and data["team"] == config["team"] == payload["user"]["team_id"]
        and container["type"] == "message"
        and data["channel"].startswith("D")
        and payload["channel"]["id"] == data["channel"]
        and payload["message"]["ts"] == data["ts"]
        and payload["message"].get("app_id", data["app"]) == data["app"]
    ):
        return data
    return None


def _active(web: WebClient, team: str, user: str) -> bool:
    profile = web.users_info(user=user)["user"]
    return (
        profile.get("id") == user
        and profile.get("team_id") == team
        and all(
            profile.get(flag) is False
            for flag in (
                "deleted",
                "is_bot",
                "is_restricted",
                "is_ultra_restricted",
            )
        )
        and not profile.get("is_stranger")
        and not profile.get("is_app_user")
    )


class Transport:
    def __init__(self, config: dict, web: WebClient, call: Call, stop: Event):
        self.config = config
        self.web = web
        self.call = call
        self.stop = stop
        self.verified = Event()
        self.throttles = self.admission_ms = 0
        self.posts = deque()
        self.channels = {}
        self.paused_until = self.users_paused_until = 0.0

    def receive(self, socket, event: dict, raw: str) -> None:
        # Use the raw SDK listener so the cap covers the whole original envelope.
        if event.get("type") == "hello":
            if event.get("connection_info", {}).get("app_id") == self.config["app"]:
                self.verified.set()
            else:
                self.verified.clear()
            return
        if (
            self.stop.is_set()
            or not self.verified.is_set()
            or event.get("type") != "interactive"
            or len(raw.encode()) > 65536
        ):
            return
        try:
            data = _click(self.config, event)
        except (KeyError, ValueError, TypeError):
            return
        if data is None:
            return
        if data["kind"] == "open_github":
            # URL buttons still deliver a Slack interaction. Never forward it to the executor.
            socket.send_socket_mode_response({"envelope_id": data["envelope_id"]})
            return
        started = time.monotonic_ns()
        try:
            result = self.call("admit_action", data)
        except (OSError, ValueError):
            return  # No ACK on a lost reply. Redelivery is deduplicated in SQLite.
        finally:
            self.admission_ms = (time.monotonic_ns() - started) // 1_000_000
        if result.get("status") in ("accepted", "duplicate", "refused"):
            socket.send_socket_mode_response({"envelope_id": data["envelope_id"]})

    def _member(self, user: str) -> bool:
        try:
            return _active(self.web, self.config["team"], user)
        except SlackApiError as error:
            if error.response.status_code == 429:
                self.throttles += 1
                self.users_paused_until = time.monotonic() + _retry_after(error)
            raise

    def health(self, connected: bool) -> None:
        self.call(
            "health",
            {
                "connected": connected,
                "slack_throttles": self.throttles,
                "admission_ms": self.admission_ms,
            },
        )

    def step(self) -> None:
        job = self.call("claim_notification", {k: self.config[k] for k in ("team", "app")})
        if not job:
            return
        if "verify_user" in job:
            user = job["verify_user"]
            try:
                active = time.monotonic() >= self.users_paused_until and self._member(user)
            except PROVIDER_ERRORS:
                active = False
            self.call("verify_user", {"user": user, "nonce": job["nonce"], "active": active})
            return
        receipt = {k: job[k] for k in ("id", "version", "channel", "ts")}
        receipt.update(self._deliver(job))
        self.call("complete_notification", receipt)

    def _delay(self, job: dict) -> int:
        now = time.monotonic()
        while self.posts and self.posts[0] <= now - 60:
            self.posts.popleft()
        self.channels = {k: t for k, t in self.channels.items() if t > now}
        deadline = max(
            self.paused_until, self.users_paused_until, self.channels.get(job["channel"], 0)
        )
        if job["ts"] is None and len(self.posts) >= 10:
            deadline = max(deadline, self.posts[0] + 60)
        return max(0, math.ceil(deadline - now))

    def _deliver(self, job: dict) -> dict:
        user, channel, ts = job["user"], job["channel"], job["ts"]
        if delay := self._delay(job):
            return {"result": "retry", "retry_after": delay}
        writing = False
        try:
            if not self._member(user):
                return {"result": "refused"}
            if channel is None and ts is None:
                dm = self.web.conversations_open(users=user, return_im=True)["channel"]
                if (
                    dm.get("user") == user
                    and dm.get("is_im") is True
                    and re.fullmatch(r"D[A-Z0-9]+", dm["id"])
                    and not any(dm.get(k) for k in ("is_ext_shared", "is_shared", "is_mpim"))
                ):
                    return {"result": "opened", "channel": dm["id"]}
                return {"result": "refused"}
            if not channel or not re.fullmatch(r"D[A-Z0-9]+", channel):
                return {"result": "refused"}
            message = render(job["rows"])
            message["metadata"] = {
                "event_type": "pr_notification",
                "event_payload": {"message_id": job["id"]},
            }
            if self.stop.is_set() or not self.verified.is_set():
                return {"result": "retry"}
            lease = {"id": job["id"], "version": job["version"]}
            lease.update(team=self.config["team"], app=self.config["app"])
            if self.call("validate_notification", lease).get("valid") is not True:
                return {"result": "retry"}
            now = time.monotonic()
            self.channels[channel] = now + 1
            writing = True
            if ts is None:
                self.posts.append(now)
                reply = self.web.chat_postMessage(
                    channel=channel, **message, parse="none", unfurl_links=False, unfurl_media=False
                )
            else:
                reply = self.web.chat_update(channel=channel, ts=ts, **message, parse="none")
            if (
                reply["channel"] != channel
                or not re.fullmatch(r"\d+\.\d+", reply["ts"])
                or (ts is not None and ts != reply["ts"])
            ):
                return {"result": "uncertain"}
            return {"result": "sent", "ts": reply["ts"]}
        except SlackApiError as error:
            response = error.response
            if response.status_code == 429:
                if time.monotonic() >= self.users_paused_until:
                    self.throttles += 1
                delay = _retry_after(error)
                self.paused_until = time.monotonic() + delay
                return {"result": "retry", "retry_after": delay}
            # Some Slack error responses can indicate partial success.
            if response.get("error") in {
                "channel_not_found",
                "not_in_channel",
                "user_not_found",
                "invalid_blocks",
                "invalid_auth",
                "missing_scope",
                "message_not_found",
                "cant_update_message",
            }:
                return {"result": "refused"}
        except PROVIDER_ERRORS:
            # A timeout after dispatch is ambiguous. Never replay the write.
            return {"result": "uncertain" if writing else "retry"}
        return {"result": "uncertain" if writing else "retry"}


def run(config: dict, call: Call, stop: Event) -> None:
    # SDK diagnostics can include response bodies and temporary connection URLs.
    logger = logging.getLogger(__name__ + ".sdk")
    logger.disabled = True
    web = WebClient(
        token=Path(config["slack_bot_token_file"]).read_text().strip(),
        timeout=5,
        retry_handlers=[],
        logger=logger,
    )
    try:
        identity = web.auth_test()
        if (
            identity["team_id"] != config["team"]
            or identity["user_id"] != config["bot_user"]
            or web.bots_info(bot=identity["bot_id"])["bot"]["app_id"] != config["app"]
        ):
            raise ValueError
    except PROVIDER_ERRORS:
        raise RuntimeError("Slack bot identity verification failed") from None
    bridge = Transport(config, web, call, stop)
    socket = SocketModeClient(
        app_token=Path(config["slack_app_token_file"]).read_text().strip(),
        logger=logger,
        web_client=web,
    )
    socket.message_listeners.append(bridge.receive)
    try:
        socket.connect()
        while not stop.is_set():
            connected = socket.is_connected() and bridge.verified.is_set()
            bridge.health(connected)
            if connected and not stop.is_set():
                bridge.step()
            stop.wait(0.5)
    except PROVIDER_ERRORS:
        raise RuntimeError("Slack transport stopped") from None
    finally:
        bridge.verified.clear()
        socket.close()
        bridge.health(False)
