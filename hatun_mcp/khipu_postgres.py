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
    replica = os.environ.get("HATUN_KHIPU_REPLICA_DSN")
    if mode is None and dsn is None and epoch is None and replica is None:
        return KhipuChain()
    if mode == "postgres-replicated":
        if not replica or not replica.strip() or replica == dsn:
            raise ChainUnavailable("Replicated Khipu requires a separate standby")
    elif mode != "postgres" or replica is not None:
        raise ChainUnavailable("Set HATUN_KHIPU_MODE=postgres for durable Khipu")
    if not dsn or not dsn.strip() or not epoch or not epoch.isascii() or not epoch.isdecimal() or int(epoch) < 1:
        raise ChainUnavailable("Durable Khipu requires its database and positive writer epoch")
    return PostgresChain(dsn, int(epoch), replica_dsn=replica)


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


def check_standby(conn, expected_identity, depth, head, expected_body):
    """Confirm replay of the precise receipt, including its signature."""
    row = conn.execute(
        "SELECT pg_is_in_recovery(), current_setting('fsync'), session_user, "
        "current_database(), checkpoint_sha256 FROM hatun_khipu.bootstrap WHERE singleton"
    ).fetchone()
    if row != (True, "on", *expected_identity):
        raise ChainUnavailable("Khipu standby identity mismatch")
    active = conn.execute(
        "SELECT NOT pg_is_wal_replay_paused() AND EXISTS (SELECT 1 FROM pg_stat_wal_receiver)"
    ).fetchone()
    if active != (True,) or check_history(conn) != (depth, head):
        raise ChainUnavailable("Khipu standby unavailable or behind")
    if expected_body is not None:
        receipt = conn.execute("SELECT body FROM hatun_khipu.receipts WHERE seq = %s",
                               (depth,)).fetchone()
        if receipt != (expected_body,):
            raise ChainUnavailable("Khipu standby receipt mismatch")


class PostgresChain(KhipuChain):
    storage_kind = "POSTGRESQL"

    def __init__(self, dsn, epoch, *, replica_dsn=None):
        self._replica_dsn = replica_dsn
        self.replication_required = replica_dsn is not None
        self._dsn = dsn
        self._epoch = epoch
        self._pid = os.getpid()
        self._lock = threading.RLock()
        self._lease = None
        self._write_pending = False
        self._process_depth = 0

    def _authority(self, conn):
        matched = conn.execute(
            "SELECT EXISTS (SELECT 1 FROM hatun_khipu.authority "
            "WHERE singleton AND writer = session_user AND epoch = %s)", (self._epoch,)
        ).fetchone()[0]
        if not matched:
            raise ChainUnavailable("Khipu writer is fenced")

    def _check_replica(self, primary, depth, head, expected_body=None):
        if self._replica_dsn is None:
            return
        row = primary.execute(
            "SELECT pg_is_in_recovery(), current_setting('fsync'), "
            "current_setting('synchronous_commit'), current_setting('synchronous_standby_names'), "
            "session_user, current_database(), checkpoint_sha256 "
            "FROM hatun_khipu.bootstrap WHERE singleton"
        ).fetchone()
        if not row or row[:4] != (False, "on", "remote_apply", "hatun_sync"):
            raise ChainUnavailable("Khipu requires the synchronous primary")
        with connect(self._replica_dsn) as replica, replica.transaction():
            replica.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            self._authority(replica)
            check_standby(replica, row[4:], depth, head, expected_body)

    def _writer(self):
        # A PostgreSQL session lock is held until close/crash. Never transfer a lease
        # over a pooled transaction connection, a fork, or a silently reconnected session.
        if self._write_pending:
            raise ChainUnavailable("Khipu writer requires recovery after an unacknowledged append")
        if os.getpid() != self._pid:
            raise ChainUnavailable("Create the Khipu chain after forking")
        if self._lease is not None:
            if self._lease.closed:
                raise ChainUnavailable("Khipu writer session lost")
            return self._lease
        conn = connect(self._dsn)
        try:
            if self.replication_required:
                conn.execute("SET synchronous_commit = 'remote_apply'")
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
                    conn = self._writer()
                    if self.replication_required:
                        with conn.transaction():
                            self._check_replica(conn, *check_history(conn))
                yield

    @contextmanager
    def _append_context(self):
        with self._lock, db_errors():
            conn = self._writer()
            with conn.transaction():
                self._authority(conn)
                depth, head = check_history(conn)
                self._check_replica(conn, depth, head)
                pending = None

                def append(receipt):
                    nonlocal pending
                    body = encoded(receipt)
                    params = (depth + 1, body, body_digest(body), receipt.receipt_id)
                    # Fence only once the database write could be in flight.
                    # Local construction or serialization errors leave the writer usable.
                    pending = (depth + 1, receipt.continuum_hash, body)
                    self._write_pending = True
                    conn.execute("INSERT INTO hatun_khipu.receipts (seq, body, checksum, receipt_id) "
                                 "VALUES (%s,%s,%s,%s)", params)
                    updated = conn.execute("UPDATE hatun_khipu.tip SET depth=%s, head=%s "
                                           "WHERE singleton AND depth=%s AND head=%s",
                                           (depth + 1, receipt.continuum_hash, depth, head))
                    if updated.rowcount != 1:
                        raise ChainUnavailable("Khipu tip changed")
                yield True, head, append
            # A successful local COMMIT is insufficient. A cancelled synchronous
            # wait can commit locally with a warning. Never acknowledge until the
            # designated standby independently returns this exact envelope.
            if pending is None:
                raise ChainUnavailable("Khipu append did not produce a receipt")
            self._check_replica(conn, *pending)
            # A failed or uncertain COMMIT or replay must leave the writer fenced.
            self._write_pending = False
            self._process_depth += 1

    def verify(self):
        try:
            with db_errors(), self._lock:
                conn = self._writer()
                with conn.transaction():
                    self._authority(conn)
                    self._check_replica(conn, *check_history(conn))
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
