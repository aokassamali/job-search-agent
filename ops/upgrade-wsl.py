"""Back up the existing WSL database and activate the checked-out release."""
import ast
from contextlib import closing, ExitStack
import fcntl
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data/agent.db"
UNIT = "jobagent.service"
SYSTEMCTL = ("systemctl", "--user")
TABLES = ("jobs", "feedback", "picks", "stretch_picks", "job_scores", "application_links",
          "application_events", "job_availability", "contact_openings", "contact_events", "blind_reviews",
          "company_checks", "company_sites", "company_usage")
RECOVERY = "docs/scheduling.md#upgrade-recovery"


def output(*args):
    return subprocess.check_output(args, text=True).strip()


def target_schema():
    # Before uv sync, the installed package and its dependencies may be out of date.
    source = (ROOT / "src/jobagent/db.py").read_text(encoding="utf-8")
    for node in ast.parse(source).body:
        if (isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == "SCHEMA_VERSION" and isinstance(node.value, ast.Constant)
                and type(node.value.value) is int):
            return node.value.value
    raise RuntimeError("Could not read jobagent.db.SCHEMA_VERSION.")


def property_of_unit(name):
    return output(*SYSTEMCTL, "show", UNIT, f"--property={name}", "--value")


def lock_stage(stack, name):
    handle = stack.enter_context(DB.with_suffix(f".{name}.lock").open("a"))
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise RuntimeError(f"{name} is busy. Let it finish and rerun this command.") from None


def database(mode="ro"):
    # Never create an empty database in place of a missing installation.
    return closing(sqlite3.connect(f"{DB.as_uri()}?mode={mode}", uri=True, timeout=3))


def stopped_state(state):
    if state == "inactive":
        return state
    if state == "failed" and property_of_unit("MainPID") == "0" and property_of_unit("ExecMainStatus") == "143":
        return state
    raise RuntimeError("Could not confirm a safe stop. Check jobagent.service before retrying.")


def stop_unit():
    # The observed unit state decides whether the stop succeeded, including a legacy SIGTERM exit.
    subprocess.run([*SYSTEMCTL, "stop", UNIT], check=False)
    return stopped_state(property_of_unit("ActiveState"))


def stop_when_idle():
    state = property_of_unit("ActiveState")
    if state == "active":
        if property_of_unit("SubState") != "running":
            raise RuntimeError("Check jobagent.service before retrying.")
        pid = property_of_unit("MainPID")
        if Path(f"/proc/{pid}/cwd").resolve(strict=True) != ROOT:
            raise RuntimeError("The running service belongs to another checkout.")
    else:
        stopped_state(state)
    # Reserve the writer slot so a new stage cannot mark itself running
    # between the check and systemd stop. Closing rolls back the empty transaction.
    with database("rw") as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("""SELECT 1 FROM runs WHERE status='running'
                         AND run_date >= date('now','localtime','-1 day') LIMIT 1""").fetchone():
            status = "Service left running." if state == "active" else "Service left stopped."
            raise RuntimeError(f"A recent run is still marked active. {status} Retry when idle.")
        return stop_unit() if state == "active" else state


def reset_if_failed(state):
    if state == "failed":
        subprocess.run([*SYSTEMCTL, "reset-failed", UNIT], check=True)


def counts(db):
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    result = {table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
              for table in TABLES if table in tables}
    if "feedback" in result:
        result["applied jobs"] = db.execute(
            "SELECT count(DISTINCT job_id) FROM feedback WHERE action='applied'").fetchone()[0]
    return result


def backup(folder):
    target = folder / "previous.db"
    target.touch(mode=0o600, exist_ok=False)
    with database() as source, closing(sqlite3.connect(target)) as copy:
        source.backup(copy)
        if copy.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise RuntimeError("Backup integrity check failed. Migration cancelled.")
        before = counts(copy)
    print(f"Verified private backup at {target}", flush=True)
    return before


def verify_database(target, before):
    with database() as db:
        if db.execute("PRAGMA user_version").fetchone() != (target,) or (
            db.execute("PRAGMA quick_check").fetchall() != [("ok",)]
        ):
            raise RuntimeError(f"Database verification failed for schema {target}.")
        after = counts(db)
    for name, old in before.items():
        if name not in after:
            raise RuntimeError(f"Missing {name} after migration.")
        new = after[name]
        print(f"{name} · {old} -> {new}", flush=True)
        if new < old or (name == "applied jobs" and new != old):
            raise RuntimeError(f"Count check failed for {name}.")


def site_port():
    try:
        settings = json.loads(DB.with_suffix(".review-web.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None  # The service creates the file on first startup.
    except (ValueError, RecursionError):
        raise RuntimeError("Invalid local site settings.") from None
    port = settings.get("port") if isinstance(settings, dict) else None
    if type(port) is not int or not 1024 <= port <= 65535:
        raise RuntimeError("Invalid saved site port.")
    return port


def site_ready(port):
    # Direct connection, no proxy, redirects, cookies or access key.
    try:
        with closing(HTTPConnection("127.0.0.1", port, timeout=1)) as http:
            http.request("GET", "/")
            with http.getresponse() as response:
                return response.status == 200
    except (OSError, HTTPException):
        return False


def start_and_verify(target):
    # Observe the lock without competing with the scheduler for its nonblocking flock.
    lock = DB.with_suffix(".scheduler.lock").stat()
    key = f"{os.major(lock.st_dev):02x}:{os.minor(lock.st_dev):02x}:{lock.st_ino}"
    subprocess.run([*SYSTEMCTL, "start", UNIT], check=True)
    pid = property_of_unit("MainPID")
    # Type=simple becomes active before Python acquires the scheduler lock.
    ready = 0
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        time.sleep(1)
        if not pid or pid == "0" or property_of_unit("MainPID") != pid:
            raise RuntimeError("Service exited during startup.")
        lines = Path("/proc/locks").read_text().splitlines()
        held = any(" FLOCK " in line and key in line.split() for line in lines)
        ready = ready + 1 if held else 0
        if ready >= 3:
            port = site_port()
            if port is None or not site_ready(port):
                continue
            subprocess.run([*SYSTEMCTL, "is-active", UNIT], check=True)
            print(f"Ready. Database schema {target} verified and jobagent scheduler running.")
            print(f"Site available at http://127.0.0.1:{port}/")
            return
    if ready >= 3:
        if port is None:
            raise RuntimeError("Service did not save a site port.")
        raise RuntimeError(f"Site did not return HTTP 200 at http://127.0.0.1:{port}/")
    raise RuntimeError("Could not confirm scheduler startup within 30 seconds.")


def upgrade(folder, release, target, stack):
    print("Checking for active work before stopping jobagent…", flush=True)
    state = stop_when_idle()
    verified = starting = False
    try:
        reset_if_failed(state)
        lock_stage(stack, "scheduler")
        print(f"Service stopped. Backing up to {folder}…", flush=True)
        before = backup(folder)
        verified = True
        print("Syncing the locked environment and applying the migration…", flush=True)
        subprocess.run(["uv", "sync", "--locked"], check=True)
        run = ["uv", "run", "--offline", "--no-sync"]
        subprocess.run([*run, "jobagent", "init"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        verify_database(target, before)
        subprocess.run([*run, "--env-file", ".env", "jobagent", "contacts"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        stack.close()  # Release the scheduler and stage locks before starting the service.
        print("Starting jobagent and checking the scheduler and site…", flush=True)
        starting = True
        start_and_verify(target)
    except (Exception, KeyboardInterrupt):
        status = "The service is stopped."
        if starting:
            try:
                reset_if_failed(stop_unit())
            except (OSError, RuntimeError, subprocess.CalledProcessError, KeyboardInterrupt):
                status = "Could not confirm the service stopped. Check jobagent.service before recovery."
        print(status, file=sys.stderr)
        print(f"The backup path is {folder / 'previous.db'}\nThe recorded release is {release}", file=sys.stderr)
        if not verified:
            print("No verified backup was made. Migration did not start. Do not restore this file.", file=sys.stderr)
        else:
            print("Keep the verified backup and the current database. Check the failure before retrying.", file=sys.stderr)
        print(f"No automatic restore was attempted. Follow {RECOVERY} before restarting.", file=sys.stderr)
        raise


def check_scorer(uv):
    command = ["systemd-run", "--user", "--wait", "--pipe", "--collect", "--quiet",
               f"--working-directory={ROOT}", uv, "run", "--offline", "--no-sync",
               "jobagent", "scorer", "check", "--quick"]
    try:
        result = subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=30)
    except subprocess.TimeoutExpired:
        reason = "the scorer check timed out after 30 seconds"
    except FileNotFoundError:
        reason = "systemd-run was not found"
    except OSError as error:
        reason = f"could not run systemd-run ({error.strerror})"
    else:
        if result.returncode == 0:
            print(result.stdout.strip())
            return
        reason = result.stderr.strip() or result.stdout.strip() or f"systemd-run exited with status {result.returncode}"
    print(f"Warning — tonight's jobs won't be scored. Scorer check failed ({reason}). "
          "The new release is still running.", file=sys.stderr)


def main():
    os.chdir(ROOT)
    os.umask(0o077)
    uv = shutil.which("uv")
    if not uv or not DB.is_file() or not Path(".env").is_file():
        raise RuntimeError("Expected uv, .env and an existing data/agent.db in this WSL installation.")
    release = output("git", "rev-parse", "--verify", "HEAD")
    if output("git", "status", "--porcelain", "--untracked-files=all", "--", "src/jobagent", "pyproject.toml", "uv.lock"):
        raise RuntimeError("Uncommitted source changes. Use a clean release before upgrading.")
    target = target_schema()
    with database() as db:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if not 24 <= version <= target:
            raise RuntimeError(f"Expected database schema 24 through {target}, found {version}.")
        size = db.execute("PRAGMA page_count").fetchone()[0] * db.execute("PRAGMA page_size").fetchone()[0]
    if shutil.disk_usage(Path.home()).free <= size:
        raise RuntimeError("Insufficient space for a database backup.")

    with ExitStack() as outer, ExitStack() as stages:
        lock_stage(outer, "upgrade")
        for name in ("triage_database", "verify_finalists", "select_daily", "contacts"):
            lock_stage(stages, name)
        folder = Path(tempfile.mkdtemp(prefix="jobagent-backup.", dir=Path.home()))
        (folder / "release").write_text(release + "\n")
        upgrade(folder, release, target, stages)
        check_scorer(uv)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, sqlite3.Error, subprocess.CalledProcessError, SyntaxError, KeyboardInterrupt) as error:
        sys.exit(f"Upgrade interrupted. {error}")
