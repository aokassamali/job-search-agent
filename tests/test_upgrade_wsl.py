"""Exercise the copied upgrade entry point without a service manager or a live site."""
import fcntl
from http.client import HTTPConnection
from io import BytesIO
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import time
from unittest.mock import Mock

import pytest

from jobagent.db import SCHEMA_VERSION, connect_db, initialize_db, stage_lock
from test_delivery import legacy_database


RELEASE = "abc1234" * 5 + "12345"
KEY = "k" * 43
SYSTEMCTL = """#!/bin/sh
set -eu
test "$1" = --user && test "$3" = jobagent.service || exit 2
read state pid code < unit
case "$2" in
    show)
        case "$4" in
            --property=ActiveState) echo "$state" ;;
            --property=SubState) echo running ;;
            --property=MainPID) echo "$pid" ;;
            --property=ExecMainStatus) echo "$code" ;;
            *) exit 2 ;;
        esac ;;
    stop)
        echo stop >> calls
        echo "${STOP_STATE:-inactive 0 0}" > unit
        exit "${STOP_EXIT:-0}" ;;
    reset-failed)
        echo reset-failed >> calls
        test "$state $pid $code" = 'failed 0 143'
        echo 'inactive 0 0' > unit ;;
    start)
        echo start >> calls
        test "$state" = inactive
        echo "active $PPID 0" > unit ;;
    is-active)
        echo is-active >> calls
        test "$state" = active ;;
    *) exit 2 ;;
esac
"""

SYSTEMD_RUN = """#!/bin/sh
set -eu
echo "$*" >> calls
read state pid code < unit
test "$state" = active
if test -n "${SCORER_FAILURE:-}"; then
    echo "$SCORER_FAILURE" >&2
    exit 1
fi
echo '6200 MiB free on the GPU.'
"""

UV = """import os, sys
from pathlib import Path
from jobagent.db import connect_db, initialize_db

args = sys.argv[1:]
with open("calls", "a") as log:
    print(" ".join(args), file=log)
assert Path("unit").read_text().strip() == "inactive 0 0"
if args == ["sync", "--locked"]:
    sys.exit(0)
assert args[:3] == ["run", "--offline", "--no-sync"]
if args[3:] == ["jobagent", "init"]:
    path = Path("data/agent.db")
    initialize_db(path)
    if "CHANGE" in os.environ:
        with connect_db(path) as db:
            db.execute(os.environ["CHANGE"])
else:
    assert args[3:] == ["--env-file", ".env", "jobagent", "contacts"]
    print("private contact")
"""


@pytest.fixture
def install(tmp_path, sample_data, postings, monkeypatch, capfd):
    root = tmp_path / "clone"
    for name in ("ops/upgrade-wsl.py", "src/jobagent/db.py"):
        (root / name).parent.mkdir(parents=True)
        shutil.copyfile(sample_data.parent / name, root / name)
    monkeypatch.chdir(root)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", str(sample_data.parent / "src"))
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    for name in ("CHANGE", "DIRTY", "STOP_STATE", "STOP_EXIT", "SCORER_FAILURE"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "bin").mkdir()
    git = f"""#!/bin/sh
case "$1" in
    rev-parse) echo {RELEASE} ;;
    status) echo "${{DIRTY:-}}" ;;
    *) exit 2 ;;
esac
"""
    for name, code in (("git", git), ("systemctl", SYSTEMCTL), ("systemd-run", SYSTEMD_RUN),
                       ("uv", f"#!{sys.executable}\n" + UV)):
        program = tmp_path / "bin" / name
        program.write_text(code)
        program.chmod(0o700)
    Path(".env").touch()
    Path("calls").touch()
    Path("unit").write_text(f"active {os.getpid()} 0\n")
    database = root / "data/agent.db"
    initialize_db(database)
    database.with_suffix(".review-web.json").write_text(json.dumps({"token": KEY, "port": 9832}))

    def run(*, version=26, initial=None, http=200, **env):
        if version == 29:
            with connect_db(database) as db:
                db.execute("ALTER TABLE job_availability DROP COLUMN poster")
                db.execute("PRAGMA user_version=29")
        elif version == 30:
            with connect_db(database) as db:
                for table in ("company_checks", "company_sites", "company_usage"):
                    db.execute(f"DROP TABLE {table}")
                db.execute("PRAGMA user_version=30")
        elif version < SCHEMA_VERSION:
            legacy_database(database, postings, version)
            with connect_db(database) as db:
                db.execute("DROP TABLE older_applications")
                db.execute("UPDATE feedback SET note='private feedback'")
        else:
            with connect_db(database) as db:
                db.execute(f"PRAGMA user_version={version}")
        if initial:
            Path("unit").write_text(initial + "\n")
        requests = []
        elapsed = 0

        def connect(client):
            assert (client.host, client.port) == ("127.0.0.1", 9832)
            if http is None:
                raise ConnectionRefusedError()
            client.sock = Mock()
            client.sock.sendall.side_effect = requests.append
            client.sock.makefile.return_value = BytesIO(f"HTTP/1.1 {http} response\r\nContent-Length: 0\r\n\r\n".encode())

        def sleep(seconds):
            nonlocal elapsed
            if elapsed == 0:
                # Simulate the new scheduler claiming its real flock only after start.
                assert "start" in Path("calls").read_text().splitlines()
                fcntl.flock(scheduler, fcntl.LOCK_EX | fcntl.LOCK_NB)
            elapsed += seconds

        error = None
        with monkeypatch.context() as patch, database.with_suffix(".scheduler.lock").open("a") as scheduler:
            for name, value in env.items():
                patch.setenv(name, value)
            patch.setattr(HTTPConnection, "connect", connect)
            patch.setattr(time, "sleep", sleep)
            patch.setattr(time, "monotonic", lambda: elapsed)
            mask = os.umask(0o077)
            try:
                runpy.run_path("ops/upgrade-wsl.py", run_name="__main__")
            except SystemExit as exc:
                error = str(exc)
            finally:
                os.umask(mask)
        out, err = capfd.readouterr()
        log = out + err + (error or "")
        assert all(secret not in log for secret in (KEY, "private feedback", "private contact", postings[0]["url"]))
        for request in requests:
            assert request.startswith(b"GET / HTTP/1.1\r\nHost: 127.0.0.1:9832\r\n")
            assert b"Authorization" not in request and KEY.encode() not in request
        if http == 200 and not error:
            assert requests
        return error, log, Path("calls").read_text().splitlines()

    return database, run


@pytest.mark.parametrize("initial, stop, expected", [
    (None, "inactive 0 0", ["stop"]),
    (None, "failed 0 143", ["stop", "reset-failed"]),
    ("failed 0 143", "inactive 0 0", ["reset-failed"]),
    ("inactive 0 0", "inactive 0 0", []),
])
def test_upgrade_from_26_to_31(install, tmp_path, initial, stop, expected):
    database, run = install
    error, log, calls = run(initial=initial, STOP_STATE=stop, STOP_EXIT="1" if stop.startswith("failed") else "0")
    assert error is None, log
    assert calls == expected + ["sync --locked", "run --offline --no-sync jobagent init",
                                "run --offline --no-sync --env-file .env jobagent contacts", "start", "is-active",
                                f"--user --wait --pipe --collect --quiet --working-directory={Path.cwd()} "
                                f"{tmp_path / 'bin/uv'} run --offline --no-sync jobagent scorer check --quick"]
    assert "6200 MiB" in log and "Warning" not in log
    assert "schema 31 verified" in log and "http://127.0.0.1:9832/" in log
    assert "applied jobs · 1 -> 1" in log
    for name in ("jobs", "feedback", "picks", "stretch_picks", "job_scores", "application_links",
                 "application_events", "job_availability", "contact_openings", "contact_events", "blind_reviews"):
        assert f"{name} · " in log
    folder, = tmp_path.glob("jobagent-backup.*")
    assert (folder / "release").read_text().strip() == RELEASE
    assert folder.stat().st_mode & 0o777 == 0o700
    for name in ("previous.db", "release"):
        assert (folder / name).stat().st_mode & 0o777 == 0o600
    with connect_db(folder / "previous.db", read_only=True) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (26,)
    with connect_db(database) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (31,)
        assert db.execute("SELECT ref FROM older_applications").fetchall() == [("1",)]


@pytest.mark.parametrize("failure", ["the NVIDIA tool nvidia-smi was not found", "systemd-run was not found", "timed out"])
def test_scorer_warning_leaves_verified_service_running(install, tmp_path, monkeypatch, failure):
    _, run = install
    if failure == "systemd-run was not found":
        (tmp_path / "bin/systemd-run").unlink()
    elif failure == "timed out":
        original = subprocess.run

        def timeout(command, **kwargs):
            if command[0] == "systemd-run":
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
            return original(command, **kwargs)

        monkeypatch.setattr(subprocess, "run", timeout)
    error, log, calls = run(SCORER_FAILURE=failure)
    assert error is None and calls.count("stop") == 1
    assert Path("unit").read_text().startswith("active ")
    assert "Warning" in log and "tonight's jobs won't be scored" in log and failure in log
    assert "Upgrade interrupted" not in log and "recovery" not in log


@pytest.mark.parametrize("state", ["failed 0 1", "failed 88 143", "active 88 143", "deactivating 0 143"])
def test_failed_stop_never_migrates(install, state):
    database, run = install
    error, log, calls = run(STOP_STATE=state, STOP_EXIT="1")
    assert "safe stop" in error and calls == ["stop"], log
    with connect_db(database) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (26,)


def test_refuse_unrelated_initial_failure(install):
    _, run = install
    error, _, calls = run(initial="failed 0 9")
    assert "safe stop" in error and not calls


@pytest.mark.parametrize("initial", [None, "failed 0 143"])
def test_running_stage_leaves_unit_unchanged(install, initial):
    database, run = install
    with connect_db(database) as db:
        db.execute("INSERT INTO runs(kind,run_date,status) VALUES('fetch',date('now','localtime'),'running')")
    error, _, calls = run(initial=initial)
    assert "still marked active" in error and not calls


def test_busy_lock_refuses_before_stop(install):
    database, run = install
    with stage_lock(database, "select_daily"):
        error, _, calls = run()
    assert "select_daily is busy" in error and not calls


def test_failure_before_backup_does_not_suggest_restoring(install, tmp_path):
    database, run = install
    with stage_lock(database, "scheduler"):
        error, log, calls = run()
    assert "scheduler is busy" in error and calls == ["stop"]
    assert "Migration did not start" in log and "Do not restore" in log
    assert_recovery(tmp_path, log)


def test_uncommitted_code_refuses_before_stop(install):
    _, run = install
    error, _, calls = run(DIRTY="?? src/jobagent/new.py")
    assert "Uncommitted" in error and not calls


@pytest.mark.parametrize("version", [23, SCHEMA_VERSION + 1])
def test_unsupported_schema_refuses_before_stop(install, version):
    _, run = install
    error, _, calls = run(version=version)
    assert f"24 through {SCHEMA_VERSION}" in error and not calls


def test_uses_checked_out_schema_before_sync_and_for_verification(install):
    _, run = install
    future = SCHEMA_VERSION + 1
    Path("src/jobagent/db.py").write_text(f"SCHEMA_VERSION = {future}\n")
    error, log, _ = run(CHANGE=f"PRAGMA user_version={future}")
    assert error is None and f"schema {future} verified" in log


@pytest.mark.parametrize("version", [24, 25, 27, 28, 29, 30, SCHEMA_VERSION])
def test_other_supported_schemas_and_growth(install, version):
    _, run = install
    error, log, _ = run(version=version, CHANGE="INSERT INTO feedback(job_id,action) SELECT id,'later' FROM jobs")
    assert error is None, log
    if version == 24:
        assert "application_events ·" not in log and "feedback · 2 -> 5" in log


@pytest.mark.parametrize("sql, name", [
    ("DELETE FROM picks", "picks"),
    ("DELETE FROM contact_events", "contact_events"),
    ("DROP TABLE blind_reviews", "blind_reviews"),
    ("UPDATE feedback SET action='skip'", "applied jobs"),
    ("UPDATE feedback SET action='applied'", "applied jobs"),
])
def test_loss_or_changed_application_count_blocks_restart(install, tmp_path, sql, name):
    database, run = install
    error, log, calls = run(CHANGE=sql)
    assert name in error and "start" not in calls, log
    assert_recovery(tmp_path, log)
    with connect_db(database) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (31,)  # No automatic restore.


def assert_recovery(tmp_path, log):
    folder, = tmp_path.glob("jobagent-backup.*")
    assert str(folder / "previous.db") in log and RELEASE in log
    assert "service is stopped" in log and "docs/scheduling.md#upgrade-recovery" in log
    assert Path("unit").read_text().strip() == "inactive 0 0"


@pytest.mark.parametrize("http", [None, 302, 503])
def test_unavailable_site_stops_new_service(install, tmp_path, http):
    _, run = install
    error, log, calls = run(http=http, STOP_STATE="failed 0 143")
    assert "http://127.0.0.1:9832/" in error and "Ready." not in log
    assert calls[-3:] == ["start", "stop", "reset-failed"]
    assert_recovery(tmp_path, log)
