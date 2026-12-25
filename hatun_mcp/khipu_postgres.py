"""Opt-in PostgreSQL Khipu chain. Only the admitted database login/epoch can serve."""
from __future__ import annotations

import hashlib
import json
import os
import threading
from contextlib import contextmanager
from dataclasses import fields

from .governance import KhipuChain, KhipuReceipt

# Dedicated Hatun database. Session and transaction locks share this namespace.
LOCK_NAMESPACE = 1213484622
WRITER_LOCK = 1
DRAIN_LOCK = 2


class ChainUnavailable(RuntimeError):
    pass


def configured_chain_from_env():
    dsn = os.environ.get("HATUN_KHIPU_DSN")
    epoch = os.environ.get("HATUN_KHIPU_EPOCH")
    mode = os.environ.get("HATUN_KHIPU_MODE")
    if mode is None and dsn is None and epoch is None:
        return KhipuChain()
    if mode != "postgres":
        raise ChainUnavailable("Set HATUN_KHIPU_MODE=postgres for durable Khipu")
    if not dsn or not epoch or not epoch.isascii() or not epoch.isdecimal() or int(epoch) < 1:
        raise ChainUnavailable("Durable Khipu requires its database and positive writer epoch")
    return PostgresChain(dsn, int(epoch))


@contextmanager
def db_errors():
    import psycopg
    try:
        yield
    except psycopg.Error:
        # Database errors can include connection details or private row values.
        raise ChainUnavailable("Khipu database operation unavailable") from None


def connect(dsn):
    import psycopg
    return psycopg.connect(dsn, autocommit=True, connect_timeout=4,
                           options="-c statement_timeout=8000 -c synchronous_commit=on")


def encoded(receipt):
    return json.dumps(receipt.to_dict(), sort_keys=True, separators=(",", ":"), allow_nan=False)


def body_digest(body):
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def decode(body):
    try:
        item = json.loads(body)
        if not isinstance(item, dict) or item.keys() != {f.name for f in fields(KhipuReceipt)}:
            raise ValueError
        return KhipuReceipt(**item)
    except (ValueError, TypeError):
        raise ChainUnavailable("Invalid stored Khipu receipt") from None


def check_history(conn):
    """Check order, original Hatun hash links, full envelope bytes and anchored head."""
    tip = conn.execute("SELECT depth, head FROM hatun_khipu.tip WHERE singleton").fetchone()
    if tip is None:
        raise ChainUnavailable("Khipu checkpoint is missing")
    depth, head = tip
    previous = KhipuChain.GENESIS
    count = 0
    validator = KhipuChain()
    with conn.cursor(name="hatun_verify") as rows:
        rows.execute("SELECT seq, body, checksum FROM hatun_khipu.receipts ORDER BY seq")
        for seq, body, checksum in rows:
            count += 1
            receipt = decode(body)
            if seq != count or body_digest(body) != checksum or not validator._valid_link(receipt, previous):
                raise ChainUnavailable("Khipu history verification failed")
            previous = receipt.continuum_hash
    if (count, previous) != (depth, head):
        raise ChainUnavailable("Khipu checkpoint mismatch")
    return depth, head


class PostgresChain(KhipuChain):
    storage_kind = "POSTGRESQL"

    def __init__(self, dsn, epoch):
        self._dsn = dsn
        self._epoch = epoch
        self._pid = os.getpid()
        self._lock = threading.RLock()
        self._lease = None
        self._failed_write = False
        self._process_depth = 0

    def _authority(self, conn):
        matched = conn.execute(
            "SELECT EXISTS (SELECT 1 FROM hatun_khipu.authority "
            "WHERE singleton AND writer = session_user AND epoch = %s)", (self._epoch,)
        ).fetchone()[0]
        if not matched:
            raise ChainUnavailable("Khipu writer is fenced")

    def _writer(self):
        # A PostgreSQL session lock is held until close/crash. Never transfer a lease
        # over a pooled transaction connection, a fork, or a silently reconnected session.
        if self._failed_write:
            raise ChainUnavailable("Khipu writer requires recovery after an unacknowledged append")
        if os.getpid() != self._pid:
            raise ChainUnavailable("Create the Khipu chain after forking")
        if self._lease is not None:
            if self._lease.closed:
                raise ChainUnavailable("Khipu writer session lost")
            return self._lease
        conn = connect(self._dsn)
        try:
            self._authority(conn)
            locked = conn.execute("SELECT pg_try_advisory_lock(%s, %s)",
                                  (LOCK_NAMESPACE, WRITER_LOCK)).fetchone()[0]
            if not locked:
                raise ChainUnavailable("Khipu writer already active")
            self._authority(conn)
            if conn.execute("SHOW fsync").fetchone()[0] != "on" or conn.execute("SHOW transaction_read_only").fetchone()[0] != "off":
                raise ChainUnavailable("Durable database flush is disabled")
            with conn.transaction():
                check_history(conn)
        except BaseException:
            conn.close()
            raise
        self._lease = conn
        return conn

    def close(self):
        with self._lock:
            if self._lease is not None:
                self._lease.close()

    @contextmanager
    def admission(self):
        # A distinct shared drain lock spans await points and externally executed
        # backends. Promotion requires BOTH writer and drain locks.
        with db_errors():
            with connect(self._dsn) as drain, drain.transaction():
                got = drain.execute("SELECT pg_try_advisory_xact_lock_shared(%s, %s)",
                                    (LOCK_NAMESPACE, DRAIN_LOCK)).fetchone()[0]
                if not got:
                    raise ChainUnavailable("Khipu handoff in progress")
                self._authority(drain)
                with self._lock:
                    self._writer()
                yield

    @contextmanager
    def _append_context(self):
        with self._lock:
            try:
                with self._durable_append() as append_context:
                    yield append_context
                self._process_depth += 1
            except Exception:
                if self._lease is not None:
                    self._failed_write = True
                raise

    @contextmanager
    def _durable_append(self):
        with db_errors():
            conn = self._writer()
            with conn.transaction():
                self._authority(conn)
                depth, head = check_history(conn)

                def append(receipt):
                    body = encoded(receipt)
                    conn.execute("INSERT INTO hatun_khipu.receipts (seq, body, checksum, receipt_id) "
                                 "VALUES (%s,%s,%s,%s)",
                                 (depth + 1, body, body_digest(body), receipt.receipt_id))
                    updated = conn.execute("UPDATE hatun_khipu.tip SET depth=%s, head=%s "
                                           "WHERE singleton AND depth=%s AND head=%s",
                                           (depth + 1, receipt.continuum_hash, depth, head))
                    if updated.rowcount != 1:
                        raise ChainUnavailable("Khipu tip changed")
                yield True, head, append
            # The enclosing emit() forwards and acknowledges only after COMMIT.

    def verify(self):
        try:
            with db_errors(), self._lock:
                conn = self._writer()
                with conn.transaction():
                    self._authority(conn)
                    check_history(conn)
            return True
        except ChainUnavailable:
            return False

    def _state(self):
        with db_errors(), self._lock:
            conn = self._writer()
            with conn.transaction():
                self._authority(conn)
                return check_history(conn)

    def observation(self):
        """Read the persisted checkpoint and this process's confirmed count together."""
        with self._lock:
            depth, head = self._state()
            return depth, head, self._process_depth

    def depth(self):
        return self._state()[0]

    def head_hash(self):
        return self._state()[1]

    def recent(self, n=20):
        with db_errors(), self._lock:
            conn = self._writer()
            with conn.transaction():
                self._authority(conn)
                depth, _ = check_history(conn)
                start = max(0, depth - n) if n > 0 else -n
                rows = conn.execute("SELECT body FROM hatun_khipu.receipts WHERE seq > %s ORDER BY seq",
                                    (start,))
                return [json.loads(body) for (body,) in rows]
