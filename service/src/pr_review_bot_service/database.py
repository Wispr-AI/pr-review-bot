import fcntl
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from secrets import token_urlsafe

from .config import switches

SCHEMA = """
CREATE TABLE control(id INTEGER PRIMARY KEY CHECK(id=1), schema_version INTEGER, generation TEXT,
 repo TEXT, team TEXT, app TEXT, page INTEGER DEFAULT 1, offset_in_page INTEGER DEFAULT 0,
 round INTEGER DEFAULT 1, round_incomplete INTEGER DEFAULT 0, last_sweep INTEGER, restored INTEGER DEFAULT 0);
CREATE TABLE pr_state(number INTEGER PRIMARY KEY, author TEXT, head TEXT, base TEXT,
 period TEXT, ready_since INTEGER, approvals INTEGER, observed INTEGER, closed INTEGER, seen INTEGER);
CREATE TABLE messages(id TEXT PRIMARY KEY, user TEXT, channel TEXT, ts TEXT, version INTEGER DEFAULT 1,
 state TEXT DEFAULT 'pending', updated INTEGER, retry_at INTEGER DEFAULT 0, leased INTEGER,
 dirty INTEGER DEFAULT 0);
CREATE TABLE notifications(id TEXT PRIMARY KEY, number INTEGER REFERENCES pr_state,
 message TEXT REFERENCES messages, kind TEXT, subject TEXT, sequence INTEGER, sent INTEGER,
 due INTEGER, status TEXT, started INTEGER, revision TEXT, UNIQUE(number,kind,subject,sequence));
CREATE INDEX delivery_work ON messages(state,retry_at);
CREATE INDEX next_send ON notifications(due);
CREATE INDEX message_rows ON notifications(message);
CREATE TABLE offers(id TEXT PRIMARY KEY, notification TEXT REFERENCES notifications ON DELETE CASCADE,
 generation TEXT, author TEXT, base TEXT, expires INTEGER, state TEXT);
CREATE UNIQUE INDEX current_offer ON offers(notification) WHERE state IN ('active','pending');
CREATE TABLE actions(id TEXT PRIMARY KEY, offer TEXT UNIQUE REFERENCES offers ON DELETE CASCADE,
 number INTEGER, actor TEXT, state TEXT, accepted INTEGER, completed INTEGER, request_id TEXT, reason TEXT,
 next_check INTEGER DEFAULT 0);
CREATE UNIQUE INDEX inflight ON actions(number) WHERE state IN ('accepted','dispatching','uncertain');
CREATE INDEX recheck ON actions(state,next_check);
CREATE TABLE deliveries(envelope TEXT PRIMARY KEY, action TEXT, expires INTEGER);
CREATE TABLE audit(id INTEGER PRIMARY KEY, action TEXT, actor TEXT, number INTEGER,
 operation TEXT, subject TEXT, occurred INTEGER, result TEXT, request_id TEXT);
"""


def token():
    return token_urlsafe(24)


@contextmanager
def exclusive(config):
    with open(config["db_path"] + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def connect(path):
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=rw", uri=True, timeout=0.1)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA synchronous=FULL")
    return db


def identity(cfg):
    return (cfg["repo_id"] + ":" + cfg["repository"], cfg["team"], cfg["app"])


def check(db, cfg):
    row = db.execute("SELECT schema_version,repo,team,app FROM control WHERE id=1").fetchone()
    if not row or tuple(row) != (1, *identity(cfg)):
        raise ValueError("Unexpected state identity or schema")


def require_disabled(cfg):
    if any(v for k, v in switches(cfg).items() if k.endswith("_enabled")):
        raise ValueError("Disable effects first")


def initialize(cfg):
    require_disabled(cfg)
    with exclusive(cfg):
        Path(cfg["db_path"]).touch(mode=0o600, exist_ok=False)
        with closing(connect(cfg["db_path"])) as db, db:
            db.executescript(SCHEMA)
            db.execute(
                "INSERT INTO control(id,schema_version,generation,repo,team,app) VALUES(1,1,?,?,?,?)",
                (token(), *identity(cfg)),
            )


def copy_database(cfg, source, dest, *, reset=False):
    target = Path(dest)
    tmp = target.with_name(target.name + "." + token())
    tmp.touch(mode=0o600)
    try:
        with closing(connect(source)) as src, closing(connect(tmp)) as db:
            check(src, cfg)
            src.backup(db, pages=128)
            check(db, cfg)
            db.execute("PRAGMA journal_mode=DELETE")
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("Backup integrity check failed")
            if reset:
                with db:
                    db.execute(
                        "UPDATE control SET generation=?,restored=?,page=1,offset_in_page=0,round_incomplete=0,last_sweep=NULL",
                        (token(), int(time.time() * 1000)),
                    )
                    db.execute("UPDATE offers SET state='invalidated'")
                    db.execute(
                        "UPDATE actions SET state='uncertain' WHERE state IN ('accepted','dispatching')"
                    )
                    db.execute("UPDATE messages SET state='uncertain' WHERE state='sending'")
                    db.execute(
                        "UPDATE messages SET state='retired',leased=NULL WHERE state!='uncertain'"
                    )
                    db.execute("UPDATE notifications SET status='retired'")
        if any(Path(dest + s).exists() for s in ("-wal", "-shm", "-journal")):
            raise ValueError("Destination has live SQLite sidecars")
        os.replace(tmp, target)
        fd = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        tmp.unlink(missing_ok=True)


def backup(cfg):
    copy_database(cfg, cfg["db_path"], cfg["backup_path"])


def restore(cfg):
    require_disabled(cfg)
    with exclusive(cfg):
        copy_database(cfg, cfg["backup_path"], cfg["db_path"], reset=True)
