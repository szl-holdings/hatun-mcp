"""Integration tests use an explicitly supplied, disposable PostgreSQL test cluster."""
import asyncio
import base64
import copy
import hashlib
import json
import math
import multiprocessing
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager

import psycopg
import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from psycopg import sql
from psycopg.conninfo import make_conninfo

from hatun_mcp.governance import DsseSigner, KhipuChain
from hatun_mcp.khipu_admin import promote, restore
from hatun_mcp.khipu_postgres import (
    LOCK_NAMESPACE, WRITER_LOCK, ChainUnavailable, PostgresChain, configured_chain_from_env,
)


def emit(chain, operation, signer=None):
    return chain.emit(tool="test", operation_id=operation, client_id="fixture", status="success",
                      tripwire=None, yuyay_min_axis=None, hatun_mcp_factor=0.5, puriq_score=0.5,
                      detail={"sample": [1, "ñ"]}, signer=signer).to_dict()


@pytest.fixture
def estate(tmp_path, monkeypatch):
    base = os.environ.get("HATUN_TEST_PG_DSN")
    if not base:
        pytest.skip("HATUN_TEST_PG_DSN must identify a disposable PostgreSQL test cluster")
    monkeypatch.delenv("SZL_RECEIPT_SINK", raising=False)
    suffix = uuid.uuid4().hex[:12]
    database = "hatun_test_" + suffix
    writers = ["hatun_a_" + suffix, "hatun_b_" + suffix]
    with psycopg.connect(base, autocommit=True) as owner:
        for writer in writers:
            owner.execute(sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(writer)))
        owner.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
        admin = make_conninfo(base, dbname=database)
        try:
            yield admin, writers, [make_conninfo(admin, user=w) for w in writers], tmp_path
        finally:
            owner.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database)))
            for writer in writers:
                owner.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(writer)))


def fixture_export(estate, count):
    admin, writers, _, directory = estate
    legacy = KhipuChain()
    signer = DsseSigner()
    history = [emit(legacy, str(i), signer) for i in range(count)]
    path = directory / "receipts.jsonl"
    path.write_bytes(b"".join(json.dumps(row, ensure_ascii=False).encode() + b"\n" for row in history))
    document = {"origin": "isolated-test/legacy", "source_revision": "1"*40,
                "captured_at": "2026-12-25T00:00:00Z", "depth": count,
                "head": legacy.head_hash(), "export_sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    checkpoint = directory / "checkpoint.json"
    checkpoint.write_text(json.dumps(document))
    args = dict(writer=writers[0], checkpoint_path=checkpoint,
                expected_checkpoint_digest=hashlib.sha256(checkpoint.read_bytes()).hexdigest())
    return history, path, args


def _process_writer(pipe, dsn, epoch):
    chain = PostgresChain(dsn, epoch)
    try:
        while True:
            command = pipe.recv()
            try:
                if command == "stop":
                    break
                if command == "check":
                    result = chain.verify()
                elif command == "observation":
                    result = chain.observation()
                elif command == "history":
                    result = chain.recent(0)
                elif command == "concurrent":
                    with ThreadPoolExecutor(max_workers=4) as pool:
                        result = list(pool.map(lambda i: emit(chain, "job-" + str(i)), range(12)))
                else:
                    result = emit(chain, command)
            except ChainUnavailable:
                result = "FENCED"
            pipe.send(result)
    finally:
        chain.close()
        pipe.close()


@contextmanager
def worker(dsn, epoch):
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    process = ctx.Process(target=_process_writer, args=(child, dsn, epoch))
    process.start()
    child.close()
    try:
        yield parent
    finally:
        parent.send("stop")
        parent.close()
        process.join(10)
        assert process.exitcode == 0


def ask(worker_pipe, command):
    worker_pipe.send(command)
    assert worker_pipe.poll(15), command
    return worker_pipe.recv()


def _install_ephemeral_signer(monkeypatch):
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    monkeypatch.delenv("HATUN_MCP_SIGNING_KEY_PATH", raising=False)
    monkeypatch.setenv("HATUN_MCP_SIGNING_KEY", pem.decode())
    return key.public_key()


def test_two_process_handoff_and_complete_nonempty_restart(estate, monkeypatch):
    _install_ephemeral_signer(monkeypatch)
    admin, writers, dsns, _ = estate
    history, path, args = fixture_export(estate, 31)
    assert all(r["dsse"]["signatures"] for r in history)
    restore(admin, path, **args)
    move = dict(old_writer=writers[0], new_writer=writers[1], expected_epoch=1,
                expected_depth=len(history), expected_head=history[-1]["continuum_hash"])
    with worker(dsns[1], 2) as second:
        with worker(dsns[0], 1) as first, worker(dsns[0], 1) as duplicate:
            assert ask(first, "history") == history
            assert ask(first, "observation") == (31, history[-1]["continuum_hash"], 0)
            assert ask(second, "check") is False
            assert ask(duplicate, "check") is False
            with pytest.raises(ChainUnavailable):
                promote(admin, **move)
            first.send("concurrent")
            second.send("competing-append")
            assert second.recv() == "FENCED"
            emitted = first.recv()
            snapshot = ask(first, "history")
            assert snapshot[:31] == history
            assert len(snapshot) == 43
            assert {r["receipt_id"] for r in emitted} == {r["receipt_id"] for r in snapshot[31:]}
        with pytest.raises(ChainUnavailable):
            promote(admin, **move)  # Stale independently recorded tip
        move.update(expected_depth=43, expected_head=snapshot[-1]["continuum_hash"])
        with pytest.raises(ChainUnavailable):
            promote(admin, **{**move, "expected_epoch": 7})
        promote(admin, **move)
        with worker(dsns[0], 1) as stale, worker(dsns[1], 1) as stale_epoch:
            assert ask(stale, "late-append") == "FENCED"
            assert ask(stale_epoch, "wrong-epoch") == "FENCED"
            assert ask(second, "history") == snapshot
            continuation = ask(second, "continue")
            assert continuation["prev_hash"] == move["expected_head"]
            assert ask(second, "observation") == (44, continuation["continuum_hash"], 1)
    with worker(dsns[1], 2) as restarted:
        assert ask(restarted, "history") == [*snapshot, continuation]
        assert ask(restarted, "observation") == (44, continuation["continuum_hash"], 0)
    promote(admin, old_writer=writers[1], new_writer=writers[0], expected_epoch=2,
            expected_depth=44, expected_head=continuation["continuum_hash"])
    with worker(dsns[0], 1) as stale_a, worker(dsns[0], 3) as rollback:
        assert ask(stale_a, "former-epoch") == "FENCED"
        assert ask(rollback, "history") == [*snapshot, continuation]


def _assert_signed_history(rows, public_key):
    """Rebuild the packets and DSSE signing bytes independently of the signer."""
    previous = "0" * 64
    seen = set()
    for row in rows:
        packet = row.copy()
        dsse = packet.pop("dsse")
        continuum_hash = packet.pop("continuum_hash")
        assert packet["chain_verified"] is True
        assert packet["receipt_id"] not in seen
        seen.add(packet["receipt_id"])
        assert packet["prev_hash"] == previous
        raw = json.dumps(packet, sort_keys=True, separators=(",", ":")).encode()
        digest = hashlib.sha256(raw).hexdigest()
        assert digest == continuum_hash
        assert dsse["payloadType"] == "application/vnd.szl.hatun-mcp.response+json"
        assert dsse["_mode"] == "ECDSA-P256"
        assert len(dsse["signatures"]) == 1
        assert dsse["signatures"][0]["keyid"] == "szlholdings-ec-p256"
        payload = base64.b64decode(dsse["payload"], validate=True)
        signature = base64.b64decode(dsse["signatures"][0]["sig"], validate=True)
        expected = {"continuum_hash": digest, "receipt": packet}
        assert payload == json.dumps(expected, sort_keys=True, separators=(",", ":")).encode()
        type_bytes = dsse["payloadType"].encode()
        pae = b"DSSEv1 %d %s %d %s" % (len(type_bytes), type_bytes, len(payload), payload)
        public_key.verify(signature, pae, ec.ECDSA(hashes.SHA256()))
        previous = continuum_hash
    return previous


def _crash_after_ack(pipe, dsn):
    chain = PostgresChain(dsn, 1)
    row = emit(chain, "before-crash", DsseSigner())
    pipe.send(row)
    os._exit(73)  # Test child only. Skip graceful cleanup of the writer session.


def _acknowledged_crash(dsn):
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe(duplex=False)
    proc = ctx.Process(target=_crash_after_ack, args=(child, dsn))
    try:
        proc.start()
        child.close()
        if not parent.poll(15):
            raise TimeoutError("Writer did not acknowledge before crash")
        row = parent.recv()
        proc.join(15)
        assert proc.exitcode == 73
        return row
    finally:
        parent.close()
        child.close()
        if proc.is_alive():
            proc.terminate()
            proc.join(5)
        if proc.is_alive():
            proc.kill()
            proc.join(5)
        assert not proc.is_alive()
        proc.close()


def test_signed_acknowledgment_survives_writer_crash_promotion_and_restart(estate, monkeypatch):
    admin, writers, dsns, _ = estate
    public_key = _install_ephemeral_signer(monkeypatch)
    history, path, args = fixture_export(estate, 31)
    restore(admin, path, **args)
    acknowledged = _acknowledged_crash(dsns[0])
    expected = [*history, acknowledged]
    tip = _assert_signed_history(expected, public_key)

    # Wait for PostgreSQL to observe the lost session. Autocommit releases the
    # transaction lock immediately. Never override a live writer's authority.
    with psycopg.connect(admin, autocommit=True, options="-c statement_timeout=5000") as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s, %s)", (LOCK_NAMESPACE, WRITER_LOCK))
    _promote_and_verify(admin, writers, dsns, expected, tip, public_key)


def _promote_and_verify(admin, writers, dsns, expected, tip, public_key):
    promote(admin, old_writer=writers[0], new_writer=writers[1], expected_epoch=1,
            expected_depth=32, expected_head=tip)
    with closing(PostgresChain(dsns[0], 1)) as stale:
        with pytest.raises(ChainUnavailable):
            emit(stale, "stale-writer", DsseSigner())

    with closing(PostgresChain(dsns[1], 2)) as promoted:
        assert promoted.observation() == (32, tip, 0)
        assert promoted.recent(0) == expected
        continuation = emit(promoted, "after-crash", DsseSigner())
        assert continuation["prev_hash"] == tip
        assert promoted.observation() == (33, continuation["continuum_hash"], 1)

    with closing(PostgresChain(dsns[1], 2)) as reopened:
        rows = reopened.recent(0)
        assert rows == [*expected, continuation]
        assert reopened.observation() == (33, _assert_signed_history(rows, public_key), 0)

    # Changing only the acknowledged row's signature preserves the hash links.
    # The independent envelope verifier must still reject this copy.
    corrupted = copy.deepcopy(rows)
    entry = corrupted[31]["dsse"]["signatures"][0]
    signature = bytearray(base64.b64decode(entry["sig"], validate=True))
    signature[-1] ^= 1
    entry["sig"] = base64.b64encode(signature).decode()
    with pytest.raises(InvalidSignature):
        _assert_signed_history(corrupted, public_key)


def test_trusted_genesis_only_and_atomic_restore(estate):
    admin, _, dsns, _ = estate
    history, path, args = fixture_export(estate, 0)
    assert history == []
    unconfigured = PostgresChain(dsns[0], 1)
    assert not unconfigured.verify()
    with pytest.raises(ChainUnavailable):
        restore(admin, path, **{**args, "expected_checkpoint_digest": "0"*64})
    path.write_bytes(b"{}\n")
    with pytest.raises(ChainUnavailable):
        restore(admin, path, **args)
    with psycopg.connect(admin) as c:
        assert c.execute("SELECT to_regnamespace('hatun_khipu')").fetchone() == (None,)
    path.write_bytes(b"")
    restore(admin, path, **args)
    chain = PostgresChain(dsns[0], 1)
    try:
        assert chain.verify() and chain.depth() == 0
        assert emit(chain, "first")["prev_hash"] == KhipuChain.GENESIS
    finally:
        chain.close()


def test_registered_governance_tools_keep_the_writer_usable(estate):
    from hatun_mcp.governance import ClientRegistry
    from hatun_mcp.tools import register_governance_tools

    admin, _, dsns, _ = estate
    history, path, args = fixture_export(estate, 1)
    restore(admin, path, **args)
    chain = PostgresChain(dsns[0], 1)
    tools = {}

    class Registry:
        def tool(self):
            def register(fn):
                tools[fn.__name__] = fn
                return fn
            return register

    try:
        register_governance_tools(Registry(), chain, DsseSigner(), ClientRegistry())
        append = tools["khipu_append_and_verify"]
        parent = history[0]["continuum_hash"]
        first = asyncio.run(append({"sample": 1}, parent_hash=parent))
        assert first["verified"] and first["parent_hash_matched_tip"]
        assert first["prev_hash"] == parent

        with pytest.raises(ValueError):
            asyncio.run(append({"sample": float("inf")}))
        assert chain.verify()
        assert chain.observation() == (2, first["hash"], 1)

        bound = asyncio.run(tools["governance_pacbayes_bound"](0.5, 1.0, 100, 1e-320))
        assert math.isfinite(bound["bound"])
        last = asyncio.run(append({"sample": 2}, parent_hash=parent))
        assert last["verified"] and not last["parent_hash_matched_tip"]
        assert last["prev_hash"] == bound["receipt"]["continuum_hash"]
        assert chain.observation() == (4, last["hash"], 3)
    finally:
        chain.close()


def test_commit_refusal_and_envelope_corruption(estate):
    admin, _, dsns, _ = estate
    history, path, args = fixture_export(estate, 2)
    restore(admin, path, **args)
    chain = PostgresChain(dsns[0], 1)
    with psycopg.connect(admin, autocommit=True) as c:
        assert chain.verify()
        c.execute("CREATE FUNCTION hatun_khipu.reject_test() RETURNS trigger LANGUAGE plpgsql AS "
                  "$$ BEGIN RAISE EXCEPTION 'injected test failure'; END; $$")
        c.execute("CREATE CONSTRAINT TRIGGER reject_append AFTER INSERT ON hatun_khipu.receipts "
                  "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION hatun_khipu.reject_test()")
        with pytest.raises(ChainUnavailable):
            emit(chain, "forced-refusal")
        assert not chain.verify()
        assert c.execute("SELECT depth,head FROM hatun_khipu.tip").fetchone() == (2, history[-1]["continuum_hash"])
        chain.close()
        c.execute("DROP TRIGGER reject_append ON hatun_khipu.receipts")
        c.execute("UPDATE hatun_khipu.receipts SET body = replace(body, 'PLACEHOLDER', 'altered') WHERE seq=1")
        restarted = PostgresChain(dsns[0], 1)
        assert not restarted.verify()
        with pytest.raises(ChainUnavailable):
            emit(restarted, "after-corruption")


def test_standby_denies_before_backend_and_health_is_unready(estate, monkeypatch):
    from hatun_mcp import server, server_http
    admin, _, dsns, _ = estate
    _, path, args = fixture_export(estate, 0)
    restore(admin, path, **args)
    standby = PostgresChain(dsns[1], 2)
    monkeypatch.setattr(server, "KHIPU", standby)
    monkeypatch.setattr(server_http, "KHIPU", standby)
    calls = []

    async def backend():
        calls.append(True)
        return {"deployed": True}

    with pytest.raises(ChainUnavailable):
        asyncio.run(server.governed(tool="test", operation_id="probe", gate_text="test", backend_coro=backend()))
    assert calls == []
    response = asyncio.run(server_http.readyz(None))
    assert response.status_code == 503
    assert json.loads(response.body)["checks"]["receipt_chain"] != "VERIFIED"
    assert json.loads(response.body)["checks"]["receipt_storage"] == "POSTGRESQL"


def test_partial_configuration_never_selects_memory(monkeypatch):
    monkeypatch.setenv("HATUN_KHIPU_MODE", "postgres")
    monkeypatch.setenv("HATUN_KHIPU_EPOCH", "1")
    monkeypatch.delenv("HATUN_KHIPU_DSN", raising=False)
    with pytest.raises(ChainUnavailable):
        configured_chain_from_env()


def test_inflight_guard_prevents_promotion_after_writer_session_closes(estate):
    admin, writers, dsns, _ = estate
    _, path, args = fixture_export(estate, 0)
    restore(admin, path, **args)
    first = PostgresChain(dsns[0], 1)
    move = dict(old_writer=writers[0], new_writer=writers[1], expected_epoch=1,
                expected_depth=0, expected_head=KhipuChain.GENESIS)
    with first.admission():
        first.close()
        with pytest.raises(ChainUnavailable):
            promote(admin, **move)
    promote(admin, **move)
    assert not first.verify()


@pytest.mark.parametrize("mode,replica", [
    (None, "standby"), ("postgres", "standby"), ("postgres-replicated", None),
    ("postgres-replicated", " "), ("postgres-replicated", "primary"),
])
def test_partial_replicated_configuration_fails_closed(monkeypatch, mode, replica):
    for name, value in (("MODE", mode), ("REPLICA_DSN", replica),
                        ("DSN", "primary" if mode else None), ("EPOCH", "1" if mode else None)):
        if value is None:
            monkeypatch.delenv("HATUN_KHIPU_" + name, raising=False)
        else:
            monkeypatch.setenv("HATUN_KHIPU_" + name, value)
    with pytest.raises(ChainUnavailable):
        configured_chain_from_env()
