"""Private, per-database snapshots for the local WSL service."""

from contextlib import closing, suppress
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile

from jobagent.db import SCHEMA_VERSION, connect_db


@dataclass(frozen=True)
class Settings:
    folder: Path
    keep: int

    @classmethod
    def load(cls, config):
        if "backups" not in config:
            return None
        values = config["backups"]
        if not isinstance(values, dict) or values.keys() != {"folder", "keep"}:
            raise ValueError("Set backups.folder and backups.keep.")
        folder, keep = values["folder"], values["keep"]
        if type(keep) is not int or keep < 1:
            raise ValueError("backups.keep must be a positive integer.")
        if (not isinstance(folder, str) or "\0" in folder or
                not folder.startswith(("/", "~/")) or ".." in Path(folder).parts):
            raise ValueError("Use an absolute path or ~/folder for backups.folder.")
        path = Path(folder).expanduser()
        if path == Path.home() or path == path.parent or path.is_relative_to(Path(__file__).parents[2]):
            raise ValueError("Choose a dedicated backups.folder outside the checkout.")
        return cls(path, keep)


def _sync(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _linked(path):
    return any(p.is_symlink() for p in (*reversed(path.parents), path))


def _mkdir(path):
    if not path.parent.exists():
        _mkdir(path.parent)
    path.mkdir(mode=0o700, exist_ok=True)


def _check_folder(root, db, *, create=False):
    if _linked(root) or _linked(db):
        raise ValueError("Backup and database paths cannot be links.")
    if any(root.is_relative_to(db.absolute().parent / name) for name in ("models/nemotron", "site-art")):
        raise ValueError("Choose a backup folder outside the private files.")
    if not root.exists():
        if not create:
            return False
        _mkdir(root)
    if not root.is_dir() or root.stat().st_uid != os.getuid():
        raise ValueError("Use a backup folder owned by this account.")
    marker = root / ".database"
    identity = os.fsencode(db.resolve())
    if create and not any(root.iterdir()):
        root.chmod(0o700)
        # An unnamed Linux file disappears on process exit. Link it only
        # when complete, without replacing a concurrent owner's marker.
        directory = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fd = os.open(".", os.O_TMPFILE | os.O_WRONLY, 0o600, dir_fd=directory)
            with os.fdopen(fd, "wb") as stream:
                stream.write(identity)
                stream.flush()
                os.fsync(stream.fileno())
                os.link(f"/proc/self/fd/{stream.fileno()}", marker.name, dst_dir_fd=directory)
                os.fsync(directory)
        finally:
            os.close(directory)
        _sync(root.parent)
    elif marker.is_symlink() or not marker.is_file() or marker.read_bytes() != identity:
        raise ValueError("This backup folder does not belong to this database.")
    elif create:
        root.chmod(0o700)
    return True


def _dated(root):
    for path in root.iterdir():
        try:
            day = date.fromisoformat(path.name)
        except ValueError:
            continue
        if path.name == str(day) and not path.is_symlink() and path.is_dir():
            yield path


def _private(source, target, profile=None, boards=None):
    """Same allowlist in both directions. Publish each missing file exclusively."""
    def copy(src, dst, *, tree=False):
        if src.name in {".env", "agent.review-web.json", "nextplay.oauth.json"} or src.suffix == ".lock":
            return
        if _linked(src) or _linked(dst) or not src.exists():
            return
        if tree and src.is_dir():
            _mkdir(dst)
            for child in src.iterdir():
                copy(child, dst / child.name, tree=True)
            _sync(dst)
        elif src.is_file() and not dst.exists():
            _mkdir(dst.parent)
            with tempfile.NamedTemporaryFile(dir=dst.parent) as tmp:
                with os.fdopen(os.open(src, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
                    shutil.copyfileobj(stream, tmp)
                tmp.flush()
                os.fsync(tmp.fileno())
                os.link(tmp.name, dst)

    copy(profile or source / "master_resume.yaml", target / "master_resume.yaml")
    copy(boards or source / "companies.yaml", target / "companies.yaml")
    copy(source / "excluded_employers.json", target / "excluded_employers.json")
    copy(source / "site-art", target / "site-art", tree=True)
    copy(source / "models/nemotron", target / "models/nemotron", tree=True)
    if not _linked(target / "models") and (target / "models").is_dir():
        _sync(target / "models")
    _sync(target)


def _snapshot(path):
    # Completed snapshots have no WAL. Even listing a WAL-mode file must
    # never ask SQLite to create a shared-memory file beside it.
    if path.is_symlink() or not path.is_file():
        raise ValueError("Missing or unsafe backup database.")
    return closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True))


def _verify(conn, expected=None):
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise ValueError("This backup needs newer code.")
    if not version or expected is not None and version != expected:
        raise ValueError("Backup schema does not match.")
    if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("Backup integrity check failed.")
    conn.execute("SELECT 1 FROM runs LIMIT 1")
    return version


def _online_copy(source, path, version):
    def progress(status, remaining, total):
        # sqlite3.backup otherwise retries a busy database indefinitely.
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise sqlite3.OperationalError("Backup database busy.")

    with closing(sqlite3.connect(path)) as dest:
        source.backup(dest, pages=128, progress=progress)
        dest.execute("PRAGMA journal_mode=DELETE")
        _verify(dest, version)
    _sync(path)


def create(settings, db, day, profile=None, boards=None):
    root = settings.folder
    _check_folder(root, db, create=True)
    pending = root / ".jobagent-pending"
    final = root / day.isoformat()
    if pending.is_symlink() or final.is_symlink():
        raise ValueError("Unsafe backup directory.")
    if pending.exists():
        shutil.rmtree(pending)
    if final.is_dir():
        return
    pending.mkdir(mode=0o700)
    path = pending / "agent.db"
    path.touch(mode=0o600, exist_ok=False)
    with connect_db(db, read_only=True) as source:
        _online_copy(source, path, source.execute("PRAGMA user_version").fetchone()[0])
    _private(db.parent, pending, profile, boards)
    if not _check_folder(root, db) or pending.is_symlink() or final.is_symlink() or final.exists():
        raise ValueError("Backup destination changed during the copy.")
    pending.rename(final)
    _sync(root)
    # Reserve a slot for the copy just made, even after a clock correction.
    older = sorted((p for p in _dated(root) if p != final), reverse=True)
    for path in older[settings.keep - 1:]:
        shutil.rmtree(path)


def listing(settings, db, zone):
    root = settings.folder
    if _check_folder(root, db):
        for folder in sorted(_dated(root), reverse=True):
            path = folder / "agent.db"
            try:
                with _snapshot(path) as conn:
                    count = conn.execute("""
                        SELECT (SELECT count(DISTINCT job_id) FROM feedback WHERE action='applied')
                             + (SELECT count(*) FROM application_links WHERE job_id IS NULL)
                    """).fetchone()[0]
                stamp = datetime.fromtimestamp(path.stat().st_mtime, zone)
                size = sum(f.stat().st_size for f in folder.rglob("*") if not f.is_symlink() and f.is_file())
                label = "application" if count == 1 else "applications"
                yield f"{folder.name}   {stamp:%Y-%m-%d %H:%M %Z}   {size:,} bytes   {count} {label}"
            except (OSError, ValueError, sqlite3.Error):
                yield f"{folder.name}   Unreadable backup"


def today_note(conn, day):
    latest = conn.execute("SELECT status FROM runs WHERE kind='backup' ORDER BY run_date DESC LIMIT 1").fetchone()
    if latest and latest[0] == "failed":
        first, last = conn.execute("""
            SELECT MIN(run_date), MAX(run_date) FILTER (WHERE status='succeeded')
            FROM runs WHERE kind='backup'
        """).fetchone()
        saved = date.fromisoformat(last or first)
        if day - saved > timedelta(days=2):
            if not last:
                return "Your job data hasn't been backed up yet."
            return f"Your job data hasn't been backed up since {saved:%b} {saved.day}."
    return ""


def _install(db, staged, root):
    archive = root / datetime.now().strftime("before-restore-%Y%m%d-%H%M%S-%f")
    archive.mkdir(mode=0o700)
    # Keep the old inode at BOTH names until the atomic replacement. Even
    # a failure moving a sidecar cannot leave the main file missing.
    previous = archive / db.name
    moved = []
    try:
        if db.exists():
            os.link(db, previous)
            previous.chmod(0o600)
        for suffix in ("-wal", "-shm", "-journal"):
            path = db.with_name(db.name + suffix)
            if path.is_symlink() or path.exists() and not path.is_file():
                raise ValueError("Unsafe database sidecar.")
            if path.exists():
                saved = path.rename(archive / path.name)
                moved.append((saved, path))
                saved.chmod(0o600)
        _sync(archive)
        _sync(root)
        staged.replace(db)
    except BaseException:
        for saved, original in reversed(moved):
            saved.rename(original)
        with suppress(OSError):
            previous.unlink(missing_ok=True)
            archive.rmdir()
        raise


def restore(settings, db, stamp, yes):
    from jobagent.scheduler import scheduler_lock

    root = settings.folder
    folder = root / stamp
    installed = False
    try:
        if str(date.fromisoformat(stamp)) != stamp:
            raise ValueError("Use YYYY-MM-DD.")
        if not _check_folder(root, db) or folder.is_symlink() or not folder.is_dir():
            raise ValueError("No such backup.")
        if yes:
            _mkdir(db.parent)
        with scheduler_lock(db, preview=not yes), _snapshot(folder / "agent.db") as source:
            version = _verify(source)
            print(f"Restore {stamp}. This saves the current database in before-restore-<time>, "
                  "replaces it and fills in missing private files. Later changes will be lost.")
            if not yes:
                print("Nothing changed. Repeat with --yes to restore.")
                return
            if root.stat().st_dev != db.parent.stat().st_dev:
                raise ValueError("Keep the backup folder on the database filesystem for restore.")
            with tempfile.TemporaryDirectory(dir=db.parent) as tmp:
                staged = Path(tmp) / db.name
                staged.touch(mode=0o600)
                _online_copy(source, staged, version)
                _private(folder, db.parent)
                _install(db, staged, root)
                installed = True
                _sync(db.parent)
    except Exception as error:
        if installed:
            state = "The restored database is in place."
        elif db.exists():
            state = "The original database is still in place."
        else:
            state = "There is still no database in place."
        raise ValueError(f"{error} {state}") from error
    print("The restored database is in place.")
