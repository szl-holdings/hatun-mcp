"""Hosted-only recovery drill. Never connect to a supplied PostgreSQL endpoint."""
import json
import os
import shutil
import subprocess
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from hatun_mcp.khipu_admin import promote, restore
from hatun_mcp.khipu_postgres import ChainUnavailable
from test_khipu_postgres import (
    _acknowledged_crash, _assert_signed_history, _install_ephemeral_signer,
    _promote_and_verify, fixture_export,
)


def test_recover_signed_history_from_physical_backup(monkeypatch):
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
