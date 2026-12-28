"""Only temporary databases, backup roots and synthetic private files."""

import asyncio
from dataclasses import replace
from datetime import date, datetime, timedelta
import json
import multiprocessing
import os
from pathlib import Path
import shutil
import sqlite3
import threading
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest

from jobagent import applications, backups, demo, today
from jobagent.cli import main
from jobagent.db import SCHEMA_VERSION, connect_db, initialize_db, save_jobs, save_job_score
from jobagent.discord_bot import DiscordSettings, _daily_notice
from jobagent.pipeline.filters import load_filter_policy
from jobagent.pipeline.normalize import Job
from jobagent.scheduler import Night, Pipeline, Result, Schedule, health_line, read_stages, scheduler_lock
from test_delivery import legacy_database
from test_site import site_script


DAY = date(2026, 12, 23)
ZONE = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 12, 23, 9, tzinfo=ZONE)
PRIVATE = ("master_resume.yaml", "companies.yaml", "excluded_employers.json", "site-art/sky.webp",
           "site-art/more/leaf.webp", "models/nemotron/head.json", "models/nemotron/scorer.json")


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "records/agent.db"
    initialize_db(path)
    return path


@pytest.fixture
def settings(tmp_path, sample_data):
    settings = Schedule.load(sample_data.parent / "config.yaml").backups
    assert settings == backups.Settings(tmp_path / "home/jobagent-backups", 7)
    return settings


def write(path, value="fixture"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value)


def files(folder):
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def cli(db, *args):
    return main(["--data-dir", str(db.parent), "backups", *args])


@pytest.mark.parametrize("value", [None, [], {}, {"folder": "/tmp"}, {"folder": "", "keep": 1},
                                   {"folder": "relative", "keep": 1}, {"folder": 1, "keep": 7},
                                   *[{"folder": "~/copies", "keep": keep} for keep in (0, -2, True, 1.5, "7")]])
def test_bad_settings_at_startup(tmp_path, value):
    config = tmp_path / "config.yaml"
    write(config, json.dumps({"backups": value}))
    with pytest.raises(ValueError, match="backups"):
        Schedule.load(config)


def pipeline(db, config, **options):
    result = Pipeline(db, config, [], db.with_name("master_resume.yaml"), **options)

    async def prepare(night, as_of):
        return night.save("local", Result()), True

    result.prepare = prepare
    return result


def tick(p, when=NOW, notice=None):
    return asyncio.run(p.tick(notice or AsyncMock(return_value="sent"), clock=lambda: when))


def test_explicit_cli_opt_in_only(db, sample_data, settings, monkeypatch):
    config = sample_data.parent / "config.yaml"
    assert tick(pipeline(db, config))
    assert not settings.folder.exists()
    custom = db.parent / "config.yaml"
    values = json.loads(config.read_text())
    del values["backups"]
    write(custom, json.dumps(values))
    assert tick(pipeline(db, custom, enable_backups=True))
    assert not settings.folder.exists()
    assert "backup" not in read_stages(db, DAY)
    seen = []
    monkeypatch.setattr("jobagent.cli.run_service", lambda p, once: seen.append(p.backups) or True)
    for name in ("run", "serve"):
        assert main(["--data-dir", str(db.parent), name]) == 0
    assert seen == [settings, settings]


def test_first_check_before_search_restart_and_catch_up(db, sample_data, settings, monkeypatch):
    config = sample_data.parent / "config.yaml"
    create = Mock(wraps=backups.create)
    monkeypatch.setattr(backups, "create", create)
    for when in (NOW.replace(hour=2), NOW, NOW + timedelta(days=4, hours=1)):
        assert tick(pipeline(db, config, enable_backups=True), when)
    assert create.call_count == 2
    assert sorted(p.name for p in backups._dated(settings.folder)) == [str(DAY), "2026-12-27"]
    for day in (DAY, DAY + timedelta(days=4)):
        path = settings.folder / str(day) / db.name
        assert not read_stages(path, day)
        assert read_stages(db, day)["backup"].status == "succeeded"
    assert tick(pipeline(db, config, enable_backups=True), NOW.replace(hour=1) + timedelta(days=5))
    assert create.call_count == 2


@pytest.mark.parametrize("error", [OSError, sqlite3.OperationalError, RuntimeError])
def test_failure_is_private_retries_after_post_without_changing_picks_or_notice(
        db, settings, sample_data, monkeypatch, error, postings):
    config = sample_data.parent / "config.yaml"
    day = datetime.now(ZONE).date()
    now = datetime.combine(day, NOW.time(), ZONE)
    save_jobs(db, [Job(**postings[0])])
    save_job_score(db, 1, "fixture", dict(track="da", work_mode="remote", years_required=None, fit=8,
                   work_alignment=7, reason="Product analysis", evidence=["Analyze metrics"], flags=[]))
    create = backups.create
    attempts = Mock(side_effect=error("/sensitive/path"))
    monkeypatch.setattr(backups, "create", attempts)
    messages = []

    async def notice(when):
        messages.append(_daily_notice(db, DiscordSettings("fixture", 1, 2), when)[0])
        return "sent"

    for minutes in (0, 14, 15):
        assert tick(pipeline(db, config, enable_backups=True), now + timedelta(minutes=minutes), notice)
        assert attempts.call_count == (2 if minutes == 15 else 1)
    stages = read_stages(db, day)
    assert stages["backup"].error == f"Backup failed ({error.__name__})."
    assert "sensitive" not in str(stages)
    assert "Backup failed. Retrying in 15 minutes." in stages["health"].counts["summary"]
    assert stages["select"].counts["picks"] == 1
    assert len(messages) == 1 and "1 job is ready" in messages[0] and "backup" not in messages[0].lower()
    night = Night(db, day, lambda: now)
    night.stages["local"] = Result(counts={"scoring_failure": "offline"})
    assert "Backup failed" in health_line(night, Schedule.load(config))
    monkeypatch.setattr(backups, "create", create)
    assert tick(pipeline(db, config, enable_backups=True), now + timedelta(minutes=30), notice)
    assert len(messages) == 1
    assert "Backup" not in read_stages(db, day)["health"].counts["summary"]
    assert read_stages(settings.folder / str(day) / db.name, day)["backup"].status == "failed"


def test_cancellation_propagates(db, sample_data, monkeypatch):
    monkeypatch.setattr(backups, "create", Mock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        tick(pipeline(db, sample_data.parent / "config.yaml", enable_backups=True))
    assert not read_stages(db, DAY)


def test_site_decision_during_online_backup(db, sample_data, monkeypatch):
    policy = load_filter_policy(demo.seed(db, now=NOW))
    p = pipeline(db, sample_data.parent / "config.yaml", enable_backups=True)
    entered, saved = threading.Event(), threading.Event()
    connect = sqlite3.connect

    class Source(sqlite3.Connection):
        def backup(self, dest, **kwargs):
            def progress(status, remaining, total):
                if remaining and not entered.is_set():
                    entered.set()
                    assert saved.wait(5)
            super().backup(dest, pages=1, progress=progress)

    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: connect(*a, factory=Source, timeout=.2, **kw))

    async def check():
        task = asyncio.create_task(p._backup(Night(db, DAY, lambda: NOW)))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            assert not task.done()
            today.respond(db, policy, dict(action="later", id=1, receipt="during-backup"), now=NOW)
        finally:
            saved.set()
            await task
    asyncio.run(check())
    assert read_stages(db, DAY)["backup"].status == "succeeded"


def test_private_allowlist_permissions_links_and_wal(db, settings):
    for name in (*PRIVATE, ".env", "agent.review-web.json", "nextplay.oauth.json", "agent.scheduler.lock",
                 "logs/run", "traces/trace", "models/experiment/state", "source-pilot/index"):
        write(db.parent / name)
    (db.parent / "site-art/secret").symlink_to(db.parent / ".env")
    (db.parent / "site-art/link").symlink_to(db.parent / "logs")
    with connect_db(db) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("INSERT INTO runs(kind,run_date,status) VALUES('test','2026-12-23','succeeded')")
        conn.commit()
        backups.create(settings, db, DAY)
    folder = settings.folder / str(DAY)
    assert set(files(folder)) == {"agent.db", *PRIVATE}
    assert "test" in read_stages(folder / db.name, DAY)
    for path in [settings.folder, *settings.folder.rglob("*")]:
        assert path.stat().st_mode & 0o777 == (0o700 if path.is_dir() else 0o600)
    (db.parent / "master_resume.yaml").unlink()
    (db.parent / "master_resume.yaml").symlink_to(db.parent / ".env")
    shutil.rmtree(db.parent / "models")
    (db.parent / "models").symlink_to(folder / "models")
    backups.create(settings, db, DAY + timedelta(days=1))
    assert not (settings.folder / "2026-12-24/master_resume.yaml").exists()
    assert not (settings.folder / "2026-12-24/models").exists()


def test_prune_only_real_dates_after_publish_survives_clock_jump(db, settings, monkeypatch):
    root = settings.folder
    for i in range(8):
        backups.create(settings, db, DAY + timedelta(days=i))
    assert not (root / str(DAY)).exists()
    assert len(list(backups._dated(root))) == 7
    for name in ["2024-02-30", "20240222", "2024-W01-1", "2024-01-01.extra", "before-restore-1", "notes"]:
        write(root / name / "keep")
    write(root / "2024-03-01")
    (root / "2024-03-02").symlink_to(root / "notes")
    before = files(root)
    backwards = date(2020, 2, 29)
    with monkeypatch.context() as m:
        m.setattr(Path, "rename", Mock(side_effect=OSError))
        for i in range(7):
            with pytest.raises(OSError):
                backups.create(settings, db, backwards + timedelta(days=i))
            assert all((root / path).read_bytes() == value for path, value in before.items())
    backups.create(settings, db, backwards)
    assert (root / str(backwards) / db.name).is_file()
    assert len(list(backups._dated(root))) == 7
    assert (root / "2024-03-02").is_symlink()
    assert all((root / p).read_bytes() == v for p, v in before.items() if not p.startswith("2026-12-24/"))
    after = files(root)
    backups.create(settings, db, backwards)
    assert files(root) == after


@pytest.mark.parametrize("failure", ["schema", "integrity", "fsync", "interrupt"])
def test_unpublished_until_verified_and_synced_then_cleans_up(db, settings, monkeypatch, failure):
    root = settings.folder
    original = backups._verify
    with monkeypatch.context() as m:
        if failure == "schema":
            m.setattr(backups, "_verify", lambda conn, v: original(conn, v - 1))
        elif failure == "integrity":
            fake = Mock()
            fake.execute.return_value.fetchone.return_value = (SCHEMA_VERSION,)
            fake.execute.return_value.fetchall.return_value = [("bad",)]
            m.setattr(backups, "_verify", lambda conn, v: original(fake, v))
        elif failure == "fsync":
            sync = backups._sync
            def fail(path):
                if path.name == "agent.db":
                    raise OSError
                sync(path)
            m.setattr(backups, "_sync", fail)
        else:
            m.setattr(backups, "_private", Mock(side_effect=KeyboardInterrupt))
        with pytest.raises((ValueError, OSError, KeyboardInterrupt)):
            backups.create(settings, db, DAY)
    assert not (root / str(DAY)).exists()
    write(root / ".jobagent-pending/leftover")
    backups.create(settings, db, DAY)
    assert set(files(root / str(DAY))) == {db.name}
    assert not (root / ".jobagent-pending").exists()


def test_interrupted_first_marker_is_retryable(db, settings, monkeypatch):
    def interrupt():
        # Exit with the file open, before writing and without running cleanup.
        monkeypatch.setattr(os, "fdopen", lambda *args: os._exit(42))
        backups.create(settings, db, DAY)

    child = multiprocessing.get_context("fork").Process(target=interrupt)
    child.start()
    child.join(5)
    if child.is_alive():
        child.kill()
        child.join()
    assert child.exitcode == 42
    assert not any(settings.folder.iterdir())
    backups.create(settings, db, DAY)
    assert (settings.folder / ".database").read_bytes() == os.fsencode(db.resolve())
    assert (settings.folder / str(DAY) / db.name).is_file()


def test_owner_mismatch_before_write_or_cleanup(db, settings, monkeypatch):
    root = settings.folder
    backups.create(settings, db, DAY)
    write(root / ".jobagent-pending/keep")
    other = db.with_name("other.db")
    initialize_db(other)
    before = files(root)
    with pytest.raises(ValueError, match="belong"):
        backups.create(replace(settings, keep=1), other, DAY + timedelta(days=1))
    with pytest.raises(ValueError, match="belong"):
        backups.restore(settings, other, str(DAY), True)
    uid = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: uid + 1)
    with pytest.raises(ValueError, match="owned"):
        backups.create(settings, db, DAY)
    assert files(root) == before


def test_unmarked_and_linked_folders_refused(db, settings, tmp_path):
    root = settings.folder
    root.parent.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    root.symlink_to(other)
    with pytest.raises(ValueError):
        backups.create(settings, db, DAY)
    assert not list(other.iterdir())
    root.unlink()
    write(root / "2025-01-01/keep")
    with pytest.raises(ValueError):
        backups.create(settings, db, DAY)
    assert set(files(root)) == {"2025-01-01/keep"}
    write(root / ".database", "")
    with pytest.raises(ValueError, match="belong"):
        backups.create(settings, db, DAY)
    assert files(root) == {"2025-01-01/keep": b"fixture", ".database": b""}
    shutil.rmtree(root)
    backups.create(settings, db, DAY)
    for name in ("2026-12-24", ".jobagent-pending"):
        (root / name).symlink_to(other)
        with pytest.raises(ValueError):
            backups.create(settings, db, DAY + timedelta(days=1))
        (root / name).unlink()
    assert not list(other.iterdir())


def test_listing_and_preview_are_read_only_even_with_missing_data(db, settings, postings, capsys):
    root = settings.folder
    assert cli(db) == 0 and not root.exists()
    save_jobs(db, [Job(**postings[0])])
    applications.log_links(db, postings[0]["url"] + "\n" + postings[1]["url"])
    backups.create(settings, db, DAY)
    folder = root / str(DAY)
    os.utime(folder / db.name, (NOW.timestamp(), NOW.timestamp()))
    shutil.rmtree(db.parent)
    before = files(root)
    assert cli(db) == 0
    listing = capsys.readouterr().out
    assert f"{DAY} 09:00 PST" in listing and "bytes" in listing and "2 applications" in listing
    assert cli(db, "restore", str(DAY)) == 0
    assert "--yes" in capsys.readouterr().out
    assert before == files(root) and not db.parent.exists()


@pytest.mark.parametrize("damage", ["lock", "future", "corrupt", "missing", "linked-file", "linked-folder", "bad-date"])
def test_restore_refuses_unsafe_or_unverified_copy(db, settings, damage, capsys):
    backups.create(settings, db, DAY)
    folder = settings.folder / str(DAY)
    path = folder / db.name
    if damage == "future":
        with connect_db(path) as conn:
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION + 1}")
    elif damage == "corrupt":
        path.write_text("not a database")
    elif damage == "missing":
        path.unlink()
    elif damage == "linked-file":
        path.unlink()
        path.symlink_to(db)
    elif damage == "linked-folder":
        folder.symlink_to(folder.rename(settings.folder / "other"))
    stamp = "../other" if damage == "bad-date" else str(DAY)
    original = db.stat().st_ino
    if damage == "lock":
        with scheduler_lock(db):
            assert cli(db, "restore", stamp) == 1
            assert cli(db, "restore", stamp, "--yes") == 1
        assert "already running" in capsys.readouterr().err
    else:
        assert cli(db, "restore", stamp, "--yes") == 1
        error = capsys.readouterr().err
        assert "original database" in error
        if damage == "future":
            assert "newer code" in error
    assert db.stat().st_ino == original
    assert not list(settings.folder.glob("before-restore-*"))


def tables(path):
    with connect_db(path, read_only=True) as conn:
        return {name: conn.execute(f'SELECT * FROM "{name}"').fetchall()
                for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


@pytest.mark.parametrize("missing", ["db", "folder", "neither"])
def test_full_restore_including_private_files_and_sidecars(db, settings, missing, postings, capsys):
    applications.log_links(db, postings[0]["url"])
    for name in PRIVATE:
        write(db.parent / name, name)
    backups.create(settings, db, DAY)
    original = tables(db)
    if missing == "folder":
        shutil.rmtree(db.parent)
    else:
        applications.log_links(db, postings[1]["url"])
        before = db.read_bytes()
        if missing == "db":
            db.unlink()
        for suffix in ("-wal", "-shm", "-journal"):
            write(db.with_name(db.name + suffix), suffix)
        write(db.parent / PRIVATE[0], "edited")
        (db.parent / PRIVATE[1]).unlink()
        write(db.parent / "site-art/sky.webp", "new artwork")
    assert cli(db, "restore", str(DAY), "--yes") == 0
    assert "restored database is in place" in capsys.readouterr().out
    assert tables(db) == original
    assert db.stat().st_mode & 0o777 == 0o600
    for name in PRIVATE:
        expected = name if missing == "folder" else {PRIVATE[0]: "edited", "site-art/sky.webp": "new artwork"}.get(name, name)
        assert (db.parent / name).read_text() == expected
    if missing != "folder":
        archive, = settings.folder.glob("before-restore-*")
        if missing == "neither":
            assert (archive / db.name).read_bytes() == before
        for suffix in ("-wal", "-shm", "-journal"):
            assert (archive / (db.name + suffix)).read_text() == suffix
            assert not db.with_name(db.name + suffix).exists()


def test_restore_ignores_private_links_in_both_directions(db, settings, tmp_path):
    write(db.parent / "site-art/local")
    backups.create(settings, db, DAY)
    outside = tmp_path / "outside"
    (db.parent / "site-art").rename(outside)
    (outside / "local").unlink()
    (db.parent / "site-art").symlink_to(outside)
    (settings.folder / str(DAY) / "companies.yaml").symlink_to(db)
    assert cli(db, "restore", str(DAY), "--yes") == 0
    assert not (outside / "local").exists()
    assert not db.with_name("companies.yaml").exists()


def test_restore_legacy_then_normal_startup_migrates(db, settings, postings):
    legacy_database(db, postings, 26)
    backups.create(settings, db, DAY)
    db.unlink()
    assert cli(db, "restore", str(DAY), "--yes") == 0
    with connect_db(db, read_only=True) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (26,)
    assert main(["--data-dir", str(db.parent), "init"]) == 0
    with connect_db(db, read_only=True) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)
        assert conn.execute("SELECT delivered_at FROM picks WHERE job_id=1").fetchone()[0]
        assert conn.execute("SELECT count(*) FROM feedback WHERE action='applied'").fetchone() == (1,)


@pytest.mark.parametrize("step", ["verify", "temp", "copy", "private", "archive", "link", "-wal", "-shm",
                                  "-journal", "flush", "replace", "after"])
def test_restore_failure_reports_which_database_is_live(db, settings, step, monkeypatch, capsys):
    backups.create(settings, db, DAY)
    snapshot = db.read_bytes()
    with connect_db(db) as conn:
        conn.execute("INSERT INTO runs(kind,run_date,status) VALUES('later','2026-12-24','succeeded')")
    original = db.read_bytes()
    assert original != snapshot
    for suffix in ("-wal", "-shm", "-journal"):
        write(db.with_name(db.name + suffix), suffix)
    fail = Mock(side_effect=OSError("interrupted"))
    if step in {"verify", "copy", "private"}:
        monkeypatch.setattr(backups, "_" + ("online_copy" if step == "copy" else step), fail)
    elif step == "temp":
        monkeypatch.setattr(backups.tempfile, "TemporaryDirectory", fail)
    elif step == "link":
        monkeypatch.setattr(os, "link", fail)
    elif step in {"flush", "after"}:
        sync = backups._sync
        def flush(path):
            if step == "flush" and path.name.startswith("before-restore-") or step == "after" and path == db.parent and db.read_bytes() != original:
                fail()
            sync(path)
        monkeypatch.setattr(backups, "_sync", flush)
    else:
        action = {"archive": "mkdir", "replace": "replace"}.get(step, "rename")
        real = getattr(Path, action)
        def interrupt(path, *args, **kwargs):
            if (step == "archive" and path.name.startswith("before-restore-") or
                    step == "replace" and path.name == db.name or path.name == db.name + step):
                fail()
            return real(path, *args, **kwargs)
        monkeypatch.setattr(Path, action, interrupt)
    assert cli(db, "restore", str(DAY), "--yes") == 1
    error = capsys.readouterr().err
    fail.assert_called_once()
    if step == "after":
        assert "restored database is in place" in error
        assert tables(db) == tables(settings.folder / str(DAY) / db.name)
    else:
        assert "original database is still in place" in error
        assert db.read_bytes() == original
        for suffix in ("-wal", "-shm", "-journal"):
            assert db.with_name(db.name + suffix).read_text() == suffix


def test_today_warns_after_three_days_without_a_first_backup(db, sample_data):
    policy = load_filter_policy(sample_data.parent / "config.yaml")

    def note(days):
        return today.respond(db, policy, {"action": "list"}, now=NOW + timedelta(days=days))["backupNote"]

    Night(db, DAY, lambda: NOW).save("backup", Result("failed"))
    assert not note(2)
    later = Night(db, DAY + timedelta(days=3), lambda: NOW + timedelta(days=3))
    later.save("backup", Result("failed"))
    assert note(3) == "Your job data hasn't been backed up yet."
    later.save("backup", Result())
    assert not note(3)


def test_today_only_reads_history_and_stays_quiet_until_day_three(db, sample_data, settings, monkeypatch):
    policy = load_filter_policy(sample_data.parent / "config.yaml")
    def listing(when, **kw):
        return today.respond(db, kw.pop("policy", policy), {"action": "list"}, now=when, **kw)

    real = backups.today_note
    def read_only(conn, day):
        assert conn.in_transaction and conn.row_factory == sqlite3.Row
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("UPDATE runs SET status='failed'")
        return real(conn, day)
    monkeypatch.setattr(backups, "today_note", read_only)
    monkeypatch.setattr(backups, "_check_folder", lambda *a, **kw: pytest.fail("Today accessed the backup folder"))
    assert not listing(NOW)["backupNote"]
    Night(db, DAY, lambda: NOW).save("backup", Result())
    later = NOW + timedelta(days=3)
    assert not listing(later)["backupNote"]
    failed = Night(db, DAY + timedelta(days=2), lambda: NOW + timedelta(days=2))
    failed.save("backup", Result("failed", error="<untrusted>"))
    assert not listing(later - timedelta(hours=10))["backupNote"]
    assert not listing(later, demo=True)["backupNote"]
    assert not listing(later, policy=replace(policy, backups_enabled=False))["backupNote"]
    shown = listing(later)
    assert shown["backupNote"] == "Your job data hasn't been backed up since Dec 23."
    Night(db, DAY + timedelta(days=3), lambda: later).save("backup", Result())
    assert not listing(later)["backupNote"] and not settings.folder.exists()
    site_script("", """
        showList({...fixture,backupNote:"<b>note</b>"},0);
        assert.equal(get("backup").textContent,"<b>note</b>");
        assert.equal(get("backup").hidden,false);
        showList({...fixture,backupNote:""},0);
        assert.equal(get("backup").hidden,true);
    """, fixture=shown)


def test_changed_marker_blocks_publication_and_pruning(db, settings, monkeypatch):
    settings = replace(settings, keep=1)
    backups.create(settings, db, DAY)
    original = backups._private

    def switch(*args):
        original(*args)
        write(settings.folder / ".database", "other")

    monkeypatch.setattr(backups, "_private", switch)
    with pytest.raises(ValueError, match="belong"):
        backups.create(settings, db, DAY + timedelta(days=1))
    assert (settings.folder / str(DAY) / db.name).is_file()
    assert not (settings.folder / "2026-12-24").exists()


def test_backup_receipt_write_failure_does_not_repeat_delivery(db, sample_data, monkeypatch, capsys):
    p = pipeline(db, sample_data.parent / "config.yaml", enable_backups=True)
    save = Night.save
    def interrupted(night, name, result):
        if name == "backup":
            raise sqlite3.OperationalError("private path")
        return save(night, name, result)

    notice = AsyncMock(return_value="sent")
    with monkeypatch.context() as m:
        m.setattr(Night, "save", interrupted)
        assert tick(p, NOW, notice)
    assert "private path" not in capsys.readouterr().out
    assert tick(p, NOW, notice)
    assert read_stages(db, DAY)["backup"].status == "succeeded"
    notice.assert_awaited_once()


def test_custom_private_files_are_saved_under_default_names(db, settings, tmp_path):
    profile, boards = tmp_path / "resume", tmp_path / "boards"
    write(profile, "profile")
    write(boards, "boards")
    backups.create(settings, db, DAY, profile, boards)
    path = settings.folder / str(DAY)
    assert (path / "master_resume.yaml").read_text() == "profile"
    assert (path / "companies.yaml").read_text() == "boards"


def test_failed_restore_with_no_data(db, settings, monkeypatch, capsys):
    backups.create(settings, db, DAY)
    shutil.rmtree(db.parent)
    monkeypatch.setattr(Path, "replace", Mock(side_effect=OSError))
    assert cli(db, "restore", str(DAY), "--yes") == 1
    assert "still no database" in capsys.readouterr().err
    assert not db.exists()


@pytest.mark.parametrize("version", [29, 30, 31])
def test_restore_availability_before_and_after_poster_upgrade(db, settings, postings, version):
    save_jobs(db, [Job(**postings[0])])
    with connect_db(db) as conn:
        conn.execute("""INSERT INTO job_availability
            SELECT id,url,'active','fixture',url,1,2,'{"name":"Mira Example"}' FROM jobs""")
        if version < 31:
            for table in ("company_checks", "company_sites", "company_usage"):
                conn.execute(f"DROP TABLE {table}")
            conn.execute(f"PRAGMA user_version={version}")
        else:
            conn.execute("INSERT INTO company_usage VALUES('2026-12-28','juniper',3)")
        if version == 29:
            conn.execute("ALTER TABLE job_availability DROP COLUMN poster")
            conn.execute("PRAGMA user_version=29")
    original = tables(db)
    backups.create(settings, db, DAY)
    db.unlink()
    assert cli(db, "restore", str(DAY), "--yes") == 0
    assert tables(db) == original
    initialize_db(db)
    if version < 31:
        original.update(company_checks=[], company_sites=[], company_usage=[])
    if version == 29:
        original["job_availability"] = [(*row, None) for row in original["job_availability"]]
    assert tables(db) == original
