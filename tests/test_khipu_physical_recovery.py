"""Hosted-only recovery drill. Never connect to a supplied PostgreSQL endpoint."""
import json
import os
import shutil
import subprocess
import time
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from hatun_mcp.governance import DsseSigner
from hatun_mcp.khipu_admin import promote, restore
from hatun_mcp.khipu_postgres import ChainUnavailable, PostgresChain, configured_chain_from_env
from test_khipu_postgres import (
    _acknowledged_crash, _assert_signed_history, _install_ephemeral_signer,
    _promote_and_verify, emit, fixture_export,
)


@pytest.fixture
def private_postgres():
    if os.environ.get("HATUN_CI_PHYSICAL_RECOVERY") != "1":
        pytest.skip("Runs in the isolated GitHub-hosted recovery step")
    assert "HATUN_TEST_PG_DSN" not in os.environ
    assert not any(name.startswith("PG") for name in os.environ)
    assert "SZL_RECEIPT_SINK" not in os.environ
    bindir = Path(subprocess.check_output(["pg_config", "--bindir"], text=True).strip())

    def run(tool, *args):
        subprocess.run([bindir / tool, *args], check=True, timeout=60,
                       env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"]})

    @contextmanager
    def cluster(data):
        socket = data.with_suffix(".socket")
        socket.mkdir(mode=0o700)
        options = f"-k {socket} -p 25433 -c listen_addresses='' -c unix_socket_permissions=0700"
        try:
            run("pg_ctl", "-D", data, "-l", data.with_suffix(".log"), "-o", options,
                "-t", "20", "-w", "start")
            dsn = make_conninfo(host=str(socket), port=25433, user="hatun_owner", dbname="postgres")
            with psycopg.connect(dsn) as conn:
                assert conn.execute("SHOW listen_addresses").fetchone() == ("",)
                assert conn.execute("SHOW data_directory").fetchone() == (str(data),)
            yield dsn
        finally:
            if (data / "postmaster.pid").exists():
                run("pg_ctl", "-D", data, "-m", "fast", "-t", "20", "-w", "stop")

    return run, cluster


def test_recover_signed_history_from_physical_backup(monkeypatch, private_postgres):
    run, cluster = private_postgres
    public_key = _install_ephemeral_signer(monkeypatch)
    writers = ["hatun_a", "hatun_b"]
    with TemporaryDirectory(prefix="hatun-dr-", dir="/tmp") as directory:
        root = Path(directory)
        source, backup, recovered = root / "source", root / "backup", root / "recovered"
        run("initdb", "-D", source, "-U", "hatun_owner", "--encoding=UTF8",
            "--locale=C", "--auth-local=trust", "--auth-host=reject")
        with cluster(source) as admin:
            with psycopg.connect(admin) as conn:
                conn.execute("CREATE ROLE hatun_a LOGIN")
                conn.execute("CREATE ROLE hatun_b LOGIN")
            dsns = [make_conninfo(admin, user=writer) for writer in writers]
            history, path, args = fixture_export((admin, writers, dsns, root), 31)
            restore(admin, path, **args)
            expected = [*history, _acknowledged_crash(dsns[0])]
            tip = _assert_signed_history(expected, public_key)
            run("pg_basebackup", "--dbname", admin, "-D", backup, "--checkpoint=fast",
                "--wal-method=stream", "--manifest-checksums=SHA256", "--no-password")

        # Never start the restored cluster alongside the original. Keep the
        # physical backup untouched and verify the copied data and WAL first.
        assert not (source / "postmaster.pid").exists()
        shutil.copytree(backup, recovered)
        run("pg_verifybackup", recovered)
        with cluster(recovered) as admin:
            dsns = [make_conninfo(admin, user=writer) for writer in writers]
            with psycopg.connect(admin) as conn:
                assert conn.execute("SELECT pg_is_in_recovery()").fetchone() == (False,)
                rows = [json.loads(body) for body, in conn.execute(
                    "SELECT body FROM hatun_khipu.receipts ORDER BY seq")]
            assert rows == expected
            assert _assert_signed_history(rows, public_key) == tip
            with pytest.raises(ChainUnavailable, match="checkpoint mismatch"):
                promote(admin, old_writer=writers[0], new_writer=writers[1], expected_epoch=1,
                        expected_depth=31, expected_head=history[-1]["continuum_hash"])
            _promote_and_verify(admin, writers, dsns, expected, tip, public_key)
            print("Verified 32 restored signed receipts and 33 after promotion and reopen.")



@contextmanager
def synchronous_pair(run, cluster, admin, primary, standby):
    # Verify the backup before creating recovery files. Only cluster() supplies
    # the owner DSN, naming a private, randomly located Unix socket.
    run("pg_basebackup", "--dbname", admin, "-D", standby, "--checkpoint=fast",
        "--wal-method=stream", "--manifest-checksums=SHA256", "--no-password")
    run("pg_verifybackup", standby)
    conninfo = make_conninfo(admin, application_name="hatun_sync")
    assert "'" not in conninfo and "\n" not in conninfo
    (standby / "standby.signal").touch(exist_ok=False)
    with (standby / "postgresql.auto.conf").open("a") as config:
        config.write(f"\nprimary_conninfo = '{conninfo}'\n")
    with cluster(standby) as replica:
        with psycopg.connect(replica) as reader:
            assert reader.execute("SELECT pg_is_in_recovery()").fetchone() == (True,)
        with psycopg.connect(admin, autocommit=True) as owner:
            owner.execute("ALTER SYSTEM SET synchronous_standby_names = 'hatun_sync'")
            run("pg_ctl", "-D", primary, "reload")
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                rows = owner.execute(
                    "SELECT application_name, state, sync_state FROM pg_stat_replication"
                ).fetchall()
                if rows == [("hatun_sync", "streaming", "sync")]:
                    break
                time.sleep(0.1)
            else:
                pytest.fail("Physical standby did not enter synchronous streaming")
        yield replica


def test_synchronous_replay_and_primary_loss(monkeypatch, private_postgres):
    run, cluster = private_postgres
    key = _install_ephemeral_signer(monkeypatch)
    writers = ["hatun_a", "hatun_b"]
    with TemporaryDirectory(prefix="hatun-ha-", dir="/tmp") as directory:
        root = Path(directory)
        source, standby, replacement = root / "primary", root / "secondary", root / "third"
        run("initdb", "-D", source, "-U", "hatun_owner", "--encoding=UTF8",
            "--locale=C", "--auth-local=trust", "--auth-host=reject")
        with cluster(source) as admin:
            with psycopg.connect(admin) as owner:
                owner.execute("CREATE ROLE hatun_a LOGIN")
                owner.execute("CREATE ROLE hatun_b LOGIN")
            dsns = [make_conninfo(admin, user=w) for w in writers]
            history, path, args = fixture_export((admin, writers, dsns, root), 31)
            restore(admin, path, **args)
            with synchronous_pair(run, cluster, admin, source, standby) as replica:
                reader = make_conninfo(replica, user=writers[0])
                monkeypatch.setenv("HATUN_KHIPU_MODE", "postgres-replicated")
                monkeypatch.setenv("HATUN_KHIPU_DSN", dsns[0])
                monkeypatch.setenv("HATUN_KHIPU_REPLICA_DSN", reader)
                monkeypatch.setenv("HATUN_KHIPU_EPOCH", "1")
                with closing(PostgresChain(dsns[0], 1, replica_dsn=dsns[0])) as loop:
                    assert not loop.verify()
                with closing(configured_chain_from_env()) as writer:
                    assert writer.replication_required and writer.verify()
                    with psycopg.connect(replica, autocommit=True) as owner:
                        owner.execute("SELECT pg_wal_replay_pause()")
                        try:
                            assert not writer.verify()
                            with pytest.raises(ChainUnavailable):
                                with writer.admission():
                                    pytest.fail("Admitted a backend with paused replay")
                        finally:
                            owner.execute("SELECT pg_wal_replay_resume()")
                    assert writer.verify()
                    expected = history + [emit(writer, f"after-backup-{i}", DsseSigner())
                                          for i in range(8)]
                    # No grace period, fresh backup or catch-up query after ACK.
                    run("pg_ctl", "-D", source, "-m", "immediate", "-t", "20", "-w", "stop")
                    assert not (source / "postmaster.pid").exists()
                    assert not writer.verify()
                tip = _assert_signed_history(expected, key)
                run("pg_ctl", "-D", standby, "-t", "20", "-w", "promote")
                with psycopg.connect(replica) as owner:
                    assert owner.execute("SELECT pg_is_in_recovery()").fetchone() == (False,)
                    rows = [json.loads(body) for body, in owner.execute(
                        "SELECT body FROM hatun_khipu.receipts ORDER BY seq")]
                    assert rows == expected
                    assert _assert_signed_history(rows, key) == tip
                # Do not resume serving on an unreplicated primary.
                new_dsn = make_conninfo(replica, user=writers[1])
                with closing(PostgresChain(reader, 1, replica_dsn=dsns[0])) as degraded:
                    assert not degraded.verify()
                with synchronous_pair(run, cluster, replica, standby, replacement) as third:
                    move = dict(old_writer=writers[0], new_writer=writers[1], expected_epoch=1)
                    with pytest.raises(ChainUnavailable, match="checkpoint mismatch"):
                        promote(replica, **move, expected_depth=31,
                                expected_head=history[-1]["continuum_hash"])
                    promote(replica, **move, expected_depth=39, expected_head=tip)
                    with closing(PostgresChain(reader, 1)) as stale:
                        assert not stale.verify()
                    second = make_conninfo(third, user=writers[1])
                    with closing(PostgresChain(new_dsn, 2, replica_dsn=second)) as new:
                        assert new.verify()
                        row = emit(new, "after-primary-loss", DsseSigner())
                        assert row["prev_hash"] == tip
                    with closing(PostgresChain(new_dsn, 2, replica_dsn=second)) as reopened:
                        assert reopened.verify()
                        rows = reopened.recent(0)
                        assert rows == [*expected, row]
                        assert reopened.observation() == (40, _assert_signed_history(rows, key), 0)
                        print("Verified 31 baseline + 8 post-backup acknowledgements after "
                              "immediate primary loss, then 40 signatures after re-protection.")
                        # Simulate losing readback after a locally committed append.
                        real_check = reopened._check_replica

                        def missing_confirmation(conn, depth, head, expected_body=None):
                            if expected_body is not None:
                                return real_check(conn, depth, head, "different envelope")
                            return real_check(conn, depth, head)

                        monkeypatch.setattr(reopened, "_check_replica", missing_confirmation)
                        with pytest.raises(ChainUnavailable, match="standby receipt mismatch"):
                            emit(reopened, "uncertain", DsseSigner())
                        assert not reopened.verify()
                        with pytest.raises(ChainUnavailable, match="requires recovery"):
                            emit(reopened, "do-not-retry", DsseSigner())
                        with psycopg.connect(third) as observer:
                            assert observer.execute(
                                "SELECT depth FROM hatun_khipu.tip WHERE singleton"
                            ).fetchone() == (41,)
                        print("Unconfirmed append 41 withheld, writer fenced and retry refused.")
