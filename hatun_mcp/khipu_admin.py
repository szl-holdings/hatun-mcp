"""Offline owner operations. Credentials come only from HATUN_KHIPU_ADMIN_DSN."""
import argparse
import hashlib
import json
import os
import re
from datetime import datetime
from pathlib import Path
import sys

from psycopg import sql

from .governance import KhipuChain
from .khipu_postgres import (ChainUnavailable, DRAIN_LOCK, LOCK_NAMESPACE, WRITER_LOCK,
                             body_digest, check_history, connect, db_errors, decode, encoded)


def _locks(conn):
    for key in (WRITER_LOCK, DRAIN_LOCK):
        if not conn.execute("SELECT pg_try_advisory_xact_lock(%s,%s)",
                            (LOCK_NAMESPACE, key)).fetchone()[0]:
            raise ChainUnavailable("Current writer or in-flight request must drain first")


def _validate_writer(conn, role):
    permitted = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname=%s AND rolcanlogin "
        "AND NOT (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls) "
        "AND NOT pg_has_role(oid, session_user::regrole::oid, 'MEMBER'))", (role,)
    ).fetchone()[0]
    if not permitted:
        raise ChainUnavailable("Provide a distinct least-privileged database login")


def _grant(conn, writer):
    role = sql.Identifier(writer)
    for grant in ("USAGE ON SCHEMA hatun_khipu", "SELECT ON ALL TABLES IN SCHEMA hatun_khipu",
                  "INSERT ON hatun_khipu.receipts", "UPDATE (depth,head) ON hatun_khipu.tip"):
        conn.execute(sql.SQL("GRANT " + grant + " TO {}").format(role))


def read_checkpoint(path, expected_digest):
    raw = Path(path).read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected_digest:
        raise ChainUnavailable("Owner checkpoint digest mismatch")
    checkpoint = json.loads(raw)
    try:
        required = {"origin", "source_revision", "captured_at", "depth", "head", "export_sha256"}
        if set(checkpoint) != required or not isinstance(checkpoint["origin"], str) or not checkpoint["origin"].strip():
            raise ValueError
        if not re.fullmatch("[0-9a-f]{40}", checkpoint["source_revision"]):
            raise ValueError
        if datetime.fromisoformat(checkpoint["captured_at"]).utcoffset() is None:
            raise ValueError
        if type(checkpoint["depth"]) is not int or checkpoint["depth"] < 0:
            raise ValueError
        for field in ("head", "export_sha256"):
            if not re.fullmatch("[0-9a-f]{64}", checkpoint[field]):
                raise ValueError
    except (TypeError, ValueError):
        raise ChainUnavailable("Invalid owner checkpoint") from None
    return checkpoint


def restore(dsn, path, *, writer, checkpoint_path, expected_checkpoint_digest):
    """Import the full export, including a deliberately attested empty genesis."""
    checkpoint = read_checkpoint(checkpoint_path, expected_checkpoint_digest)
    with db_errors(), connect(dsn) as conn, conn.transaction(), open(path, "rb") as source:
        _locks(conn)
        _validate_writer(conn, writer)
        conn.execute("CREATE SCHEMA hatun_khipu")
        conn.execute("REVOKE ALL ON SCHEMA hatun_khipu FROM PUBLIC")
        conn.execute("CREATE TABLE hatun_khipu.authority (singleton boolean PRIMARY KEY CHECK(singleton), "
                     "writer name NOT NULL, epoch bigint NOT NULL CHECK(epoch>0))")
        conn.execute("CREATE TABLE hatun_khipu.tip (singleton boolean PRIMARY KEY CHECK(singleton), "
                     "depth bigint NOT NULL CHECK(depth>=0), head text NOT NULL)")
        conn.execute("CREATE TABLE hatun_khipu.receipts (seq bigint PRIMARY KEY CHECK(seq>0), "
                     "body text NOT NULL, checksum text NOT NULL, receipt_id text UNIQUE NOT NULL)")
        conn.execute("REVOKE ALL ON ALL TABLES IN SCHEMA hatun_khipu FROM PUBLIC")
        conn.execute("CREATE TABLE hatun_khipu.bootstrap (singleton boolean PRIMARY KEY CHECK(singleton), "
                     "checkpoint_sha256 text NOT NULL, checkpoint jsonb NOT NULL)")
        conn.execute("INSERT INTO hatun_khipu.bootstrap VALUES (true,%s,%s::jsonb)",
                     (expected_checkpoint_digest, json.dumps(checkpoint)))
        validator = KhipuChain()
        digest = hashlib.sha256()
        previous = validator.GENESIS
        count = 0
        for count, line in enumerate(source, start=1):
            digest.update(line)
            receipt = decode(line)
            if not validator._valid_link(receipt, previous) or receipt.chain_verified is not True:
                raise ChainUnavailable("Owner export has an invalid chain link")
            body = encoded(receipt)
            conn.execute("INSERT INTO hatun_khipu.receipts VALUES (%s,%s,%s,%s)",
                         (count, body, body_digest(body), receipt.receipt_id))
            previous = receipt.continuum_hash
        if (digest.hexdigest(), count, previous) != (checkpoint["export_sha256"], checkpoint["depth"], checkpoint["head"]):
            raise ChainUnavailable("Owner export does not match the independent checkpoint")
        conn.execute("INSERT INTO hatun_khipu.tip VALUES (true,%s,%s)", (count, previous))
        conn.execute("INSERT INTO hatun_khipu.authority VALUES (true,%s,1)", (writer,))
        check_history(conn)
        _grant(conn, writer)


def promote(dsn, *, old_writer, new_writer, expected_epoch, expected_depth, expected_head):
    """Transfer a drained chain only against an exact authority and receipt checkpoint."""
    if old_writer == new_writer:
        raise ChainUnavailable("A handoff requires distinct database logins")
    with db_errors(), connect(dsn) as conn, conn.transaction():
        _locks(conn)
        _validate_writer(conn, new_writer)
        if check_history(conn) != (expected_depth, expected_head):
            raise ChainUnavailable("Khipu handoff checkpoint mismatch")
        authority = conn.execute("UPDATE hatun_khipu.authority SET writer=%s, epoch=epoch+1 "
                                 "WHERE singleton AND writer=%s AND epoch=%s",
                                 (new_writer, old_writer, expected_epoch))
        if authority.rowcount != 1:
            raise ChainUnavailable("Khipu handoff writer or epoch mismatch")
        role = sql.Identifier(old_writer)
        conn.execute(sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA hatun_khipu FROM {}").format(role))
        conn.execute(sql.SQL("REVOKE UPDATE (depth,head) ON hatun_khipu.tip FROM {}").format(role))
        conn.execute(sql.SQL("REVOKE ALL ON SCHEMA hatun_khipu FROM {}").format(role))
        _grant(conn, new_writer)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    restore_cmd = sub.add_parser("restore")
    restore_cmd.add_argument("--file", required=True)
    restore_cmd.add_argument("--checkpoint", required=True)
    restore_cmd.add_argument("--checkpoint-sha256", required=True)
    restore_cmd.add_argument("--writer", required=True)
    move_cmd = sub.add_parser("promote")
    move_cmd.add_argument("--from-writer", required=True)
    move_cmd.add_argument("--to-writer", required=True)
    move_cmd.add_argument("--epoch", type=int, required=True)
    move_cmd.add_argument("--depth", type=int, required=True)
    move_cmd.add_argument("--head", required=True)
    args = parser.parse_args()
    dsn = os.environ.get("HATUN_KHIPU_ADMIN_DSN")
    if not dsn:
        parser.error("Set HATUN_KHIPU_ADMIN_DSN through the protected operator environment")
    try:
        if args.action == "restore":
            restore(dsn, args.file, writer=args.writer, checkpoint_path=args.checkpoint,
                    expected_checkpoint_digest=args.checkpoint_sha256)
        else:
            promote(dsn, old_writer=args.from_writer, new_writer=args.to_writer,
                    expected_epoch=args.epoch, expected_depth=args.depth, expected_head=args.head)
    except (ChainUnavailable, OSError, ValueError):
        sys.exit("Khipu operation declined; check the admitted inputs and current writer")
    print("Khipu owner transaction committed")


if __name__ == "__main__":
    main()
