"""Exercise the request path with real local IPC, SQLite, and fake providers."""

import json
import os
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from unittest.mock import Mock

import pytest
from test_store import env  # noqa: F401
from test_transport import bridge, envelope  # noqa: F401
from test_worker import FakeGitHub, invoke

from pr_review_bot_service import ipc
from pr_review_bot_service.store import Store
from pr_review_bot_service.worker import Worker


def test_slack_to_github(tmp_path, env, bridge, monkeypatch):  # noqa: F811
    initial, now, cfg = env
    initial.close()
    monkeypatch.chdir(tmp_path)  # Keep the Unix socket address short on macOS.
    now[0] += 10
    cfg.update(
        authors={"7": "U1"},
        transport_uid=os.getuid(),
        executor_uid=os.getuid(),
        socket_path="s",
    )
    if not hasattr(socket, "SO_PEERCRED") and not hasattr(socket.socket, "getpeereid"):
        monkeypatch.setattr(ipc, "peer", lambda *args: None)
    bridge.config = dict(bridge.config, app=cfg["app"], team=cfg["team"])
    bridge.web.users_info.return_value = {
        "user": dict(bridge.web.users_info.return_value["user"], team_id=cfg["team"])
    }
    with ThreadPoolExecutor(max_workers=1) as pool:
        db = pool.submit(Store, cfg, lambda: now[0]).result()

        def call(*args, **kwargs):
            return pool.submit(invoke, db, *args, **kwargs).result()

        gh = FakeGitHub()
        worker = Worker(cfg, gh, call, bridge.stop)
        assert worker.scan()
        with ipc.server(cfg, call) as listener:
            io = threading.Thread(target=listener.serve_forever, daemon=True)
            io.start()
            try:
                bridge.call = partial(ipc.rpc, cfg)
                bridge.step()
                assert worker.refresh()
                bridge.step()
                slack = bridge.web.chat_postMessage.call_args.kwargs
                button = slack["blocks"][-1]["accessory"]
                assert button["action_id"] == "draft"
                event = envelope()
                payload = event["payload"]
                payload["user"]["team_id"] = payload["team"]["id"] = cfg["team"]
                payload["api_app_id"] = cfg["app"]
                payload["actions"][0]["value"] = button["value"]
                client = Mock()
                bridge.receive(client, event, json.dumps(event))
                client.send_socket_mode_response.assert_called_once()
                assert call("metrics")["pending"] == 1
                thread = threading.Thread(target=worker.action)
                thread.start()
                for _ in range(50):
                    if not thread.is_alive():
                        break
                    bridge.step()
                    thread.join(0.02)
                assert gh.writes == [1]
                bridge.receive(client, event, json.dumps(event))
                assert not worker.action()
                assert gh.writes == [1]
            finally:
                listener.shutdown()
                io.join()
                call("close")


def test_wrong_peer():
    sock = Mock()
    if hasattr(socket, "SO_PEERCRED"):
        import struct

        sock.getsockopt.return_value = struct.pack("3i", 1, 2, 3)
    else:
        sock.getpeereid.return_value = (2, 3)
    with pytest.raises(PermissionError):
        ipc.peer(sock, 42)
