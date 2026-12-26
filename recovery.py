"""Single-instance disaster recovery. PostgreSQL fences out older deployments."""
import base64
import hashlib
import hmac
import logging
import os
import sqlite3
import tempfile
import threading
import time
import zlib
from contextlib import closing
from pathlib import Path
from cryptography.fernet import Fernet

log = logging.getLogger("tomato.recovery")


class Recovery:
    def __init__(self, store, secret):
        self.store = store
        self.dsn = os.getenv("SUPABASE_BACKUP_DSN")
        self.key = Fernet(base64.urlsafe_b64encode(
            hmac.digest(secret.encode(), b"tomato/recovery/v1", hashlib.sha256)))
        self.stop = threading.Event()
        self.state = "disabled"
        self.saved = None
        self.restored = False

    def connect(self):
        import psycopg
        return psycopg.connect(self.dsn)

    def encode(self):
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory) / "copy.db"
            with self.store.read() as source, closing(sqlite3.connect(file)) as target:
                source.backup(target)
            return self.key.encrypt(zlib.compress(file.read_bytes(), 3))

    def restore(self, payload):
        raw = zlib.decompress(self.key.decrypt(bytes(payload)))
        file = Path(self.store.path)
        file.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=file.parent) as directory:
            tmp = Path(directory) / "restore.db"
            tmp.write_bytes(raw)
            with closing(sqlite3.connect(tmp)) as db:
                if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise RuntimeError("Invalid checkpoint")
                db.execute("SELECT id FROM orders LIMIT 1")
            if file.exists():
                raise RuntimeError("Refusing to overwrite an existing local database")
            with closing(sqlite3.connect(tmp)) as source, closing(sqlite3.connect(file)) as dest:
                source.backup(dest)
        self.restored = True

    def start(self):
        if not self.dsn:
            return
        if not os.getenv("JWT_SECRET"):
            raise RuntimeError("Recovery requires stable JWT_SECRET")
        with self.connect() as pg:
            row = pg.execute("""SELECT revision,payload,extract(epoch from saved_at)
                FROM dispatch_private.checkpoints WHERE slot=1 FOR UPDATE""").fetchone()
            if row:
                self.restore(row[1])
                self.saved = float(row[2])
                self.revision = row[0]+1
                pg.execute("UPDATE dispatch_private.checkpoints SET revision=%s WHERE slot=1",
                           (self.revision,))
            else:
                self.store.initialize()
                self.revision = 1
                pg.execute("""INSERT INTO dispatch_private.checkpoints(slot,revision,payload)
                    VALUES(1,1,%s)""",(self.encode(),))
                self.saved = time.time()
        self.state = "connected"
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        with self.store.read() as watcher:
            version = None
            while True:
                stopping = self.stop.wait(15)
                try:
                    current = watcher.execute("PRAGMA data_version").fetchone()[0]
                    if current != version:
                        data = self.encode()
                        with self.connect() as pg:
                            change = pg.execute("""UPDATE dispatch_private.checkpoints
                                SET payload=%s,saved_at=now()
                                WHERE slot=1 AND revision=%s""",(data,self.revision))
                            if change.rowcount != 1:
                                self.state = "superseded"
                                return
                        version = current
                        self.saved = time.time()
                        self.state = "connected"
                except Exception as exc:
                    self.state = "retrying"
                    log.warning("Checkpoint unavailable (%s)",type(exc).__name__)
                if stopping:
                    return

    def close(self):
        self.stop.set()
        if hasattr(self,"thread"):
            self.thread.join(timeout=18)
