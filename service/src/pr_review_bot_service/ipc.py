import json
import os
import socket
import struct
import time
from pathlib import Path
from socketserver import StreamRequestHandler, UnixStreamServer

MAX = 65536
FIELDS = {
    "admit_action": set("envelope_id offer_id kind team user app channel ts".split()),
    "claim_notification": {"team", "app"},
    "validate_notification": {"id", "version", "team", "app"},
    "complete_notification": set("id version channel ts result".split()),
    "verify_user": {"user", "active", "nonce"},
    "health": {"connected", "slack_throttles", "admission_ms"},
}


def peer(sock, expected):
    if hasattr(socket, "SO_PEERCRED"):
        _, uid, _ = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    elif hasattr(sock, "getpeereid"):
        uid, _ = sock.getpeereid()
    else:
        raise PermissionError("Peer credentials unavailable")
    if uid != expected:
        raise PermissionError("Unexpected peer")


def encode(data):
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
    if len(payload) > MAX:
        raise ValueError("Oversized message")
    return payload


def read(stream):
    raw = stream.readline(MAX + 1)
    if not raw.endswith(b"\n") or len(raw) > MAX:
        raise ValueError("Truncated or oversized message")
    obj = json.loads(raw)
    if not isinstance(obj, dict):
        raise ValueError("Object expected")
    return obj


def dispatch(db, req):
    op = req["op"]
    data = req["data"]
    if (
        req.get("v") != 1
        or op not in FIELDS
        or not isinstance(data, dict)
        or set(req) != {"v", "op", "data", "deadline"}
        or type(req["deadline"]) is not int
        or not 0 < req["deadline"] - time.monotonic_ns() <= 2_000_000_000
    ):
        raise ValueError("Invalid request")
    expected = FIELDS[op]
    if op == "complete_notification" and "retry_after" in data:
        expected = expected | {"retry_after"}
    if data.keys() != expected:
        raise ValueError("Unexpected fields")
    for key, v in data.items():
        if key in {"connected", "active"}:
            if type(v) is not bool:
                raise ValueError
        elif key in {"version", "retry_after", "slack_throttles", "admission_ms"}:
            if type(v) is not int or not 0 <= v < 2**63:
                raise ValueError
        elif op == "complete_notification" and key in {"channel", "ts"} and v is None:
            continue
        elif not isinstance(v, str) or not 0 < len(v) <= 255:
            raise ValueError
    if op in ("claim_notification", "validate_notification"):
        for key in ("team", "app"):
            if data.pop(key) != db.cfg[key]:
                raise PermissionError("Slack identity mismatch")
    if op == "admit_action":
        result = db.admit(data)
        if result["status"] == "refused":
            db.refused += 1
        return result
    if op == "claim_notification":
        return db.claim()
    if op == "validate_notification":
        return db.validate_notification(**data)
    if op == "complete_notification":
        return db.complete(data)
    if op == "verify_user":
        return db.verify(data)
    return db.health(data)


class Handler(StreamRequestHandler):
    timeout = 1

    def handle(self):
        try:
            peer(self.request, self.server.uid)
            req = read(self.rfile)
            self.wfile.write(encode(self.server.call(dispatch, req)))
        except Exception:
            # Closing without an ACK leaves ambiguous admission to durable deduplication.
            return


def server(cfg, call):
    path = Path(cfg["socket_path"])
    if path.is_socket():
        path.unlink()
    listener = UnixStreamServer(str(path), Handler)
    listener.uid = cfg["transport_uid"]
    listener.call = call
    os.chmod(path, 0o660)
    return listener


def rpc(cfg, op, data):
    deadline = time.monotonic_ns() + 2_000_000_000
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(1.9)
        sock.connect(cfg["socket_path"])
        peer(sock, cfg["executor_uid"])
        sock.sendall(encode(dict(v=1, op=op, data=data, deadline=deadline)))
        with sock.makefile("rb") as stream:
            return read(stream)
