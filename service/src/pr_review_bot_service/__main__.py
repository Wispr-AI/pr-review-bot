import argparse
import json
import os
import signal
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from threading import Event, Thread

from . import database, ipc
from .github import GitHub
from .store import Store
from .worker import Worker, heartbeat


def executor(cfg, stop):
    with database.exclusive(cfg), ThreadPoolExecutor(max_workers=1) as owner:
        store_type, worker_type, client_type = Store, Worker, GitHub
        if cfg.get("merge_manifest_file"):
            from .merge import MergeGitHub
            from .merge_delivery import MergeStore, MergeWorker

            store_type, worker_type, client_type = MergeStore, MergeWorker, MergeGitHub
        db = owner.submit(store_type, cfg).result()

        def call(method, *args, **kwargs):
            if callable(method):
                return owner.submit(method, db, *args, **kwargs).result()
            return owner.submit(getattr(db, method), *args, **kwargs).result()

        worker = worker_type(cfg, client_type(cfg), call, stop)
        with ipc.server(cfg, call) as listener:
            io = Thread(target=listener.serve_forever, daemon=True)
            work = Thread(target=worker.run, daemon=True)
            io.start()
            work.start()
            try:
                while not stop.is_set():
                    if not work.is_alive() or not io.is_alive():
                        raise RuntimeError("Worker stopped")
                    heartbeat(cfg, call, worker.github.throttles)
                    stop.wait(10)
            finally:
                stop.set()
                listener.shutdown()
                work.join(30)
                call("close")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=["executor", "transport", "init", "backup", "restore"])
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    cfg = json.loads(args.config.read_text())
    uid = cfg["transport_uid" if args.operation == "transport" else "executor_uid"]
    if os.geteuid() != uid or not uid or cfg["transport_uid"] == cfg["executor_uid"]:
        raise PermissionError("Expected distinct non-root service users")
    os.umask(0o077)
    stop = Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    if args.operation == "executor":
        executor(cfg, stop)
    elif args.operation == "transport":
        from .transport import run

        run(cfg, partial(ipc.rpc, cfg), stop)
    else:
        {"init": database.initialize, "backup": database.backup, "restore": database.restore}[
            args.operation
        ](cfg)


if __name__ == "__main__":
    main()
