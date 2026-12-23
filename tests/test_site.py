"""Exercise the shared listener, its browser boundaries and the isolated demo."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
from threading import Event, Thread
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx
import pytest

from jobagent import applications, review_web as web, service
from jobagent.cli import main
from jobagent.db import SCORE_REVISION, connect_db
from jobagent.pipeline import reviews
from test_annotations import POST
from test_reviews import add, config


TODAY = "/api/today"
TRACKER = "/api/tracker"
PRACTICE = "/api/practice"
PAGES = ("/", "/applied", "/people", "/archive", "/outcomes", "/practice")
ASSETS = ("/site.css", "/site.js", "/today.css", "/today.js",
          "/tracking.css", "/tracking.js", "/practice.css", "/practice.js")
TEST_KEY = "synthetic-test-token"


@contextmanager
def client(database, config, grant=web.Access(0, TEST_KEY)):
    with web.SiteServer(database, config, grant) as server:
        origin = f"http://127.0.0.1:{server.server_port}"
        assert server.server_address[0] == "127.0.0.1"
        headers = {"Authorization": "Bearer " + grant.token, "Origin": origin}
        worker = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        worker.start()
        try:
            with httpx.Client(base_url=origin, headers=headers, trust_env=False) as http:
                yield http
        finally:
            server.shutdown()
            worker.join()


def protected(response):
    headers = response.headers
    assert headers["cache-control"] == "no-store"
    assert headers["referrer-policy"] == "no-referrer"
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["x-frame-options"] == "DENY"
    assert "access-control-allow-origin" not in headers
    csp = headers["content-security-policy"]
    for rule in ("default-src 'none'", "script-src 'self'", "style-src 'self'", "connect-src 'self'",
                 "base-uri 'none'", "frame-ancestors 'none'", "form-action 'none'"):
        assert rule in csp.split("; ")
    assert "unsafe-" not in csp


def test_loopback_permissions_and_packaged_assets(database, config, suggestions, caplog):
    with client(database, config) as http:
        # The public shell must load before a browser can read the fragment or localStorage.
        http.headers.pop("Authorization")
        http.headers.pop("Origin")
        for path in PAGES + ASSETS:
            page = http.get(path)
            assert page.status_code == 200
            protected(page)
            assert all(secret not in page.text for secret in (TEST_KEY, "Ada Example", suggestions.profile))
            assert "innerHTML" not in page.text
            if path in PAGES:
                assert all(f'href="{route}"' in page.text for route in PAGES)
                assert '<code class="command">uv run' in page.text
                assert 'src="/site.js"' in page.text
                for flag in ("--link", "--demo"):
                    assert f"uv run --offline --no-sync jobagent site {flag}" in page.text
                assert "WSL" in page.text and "job-search-agent" in page.text
                assert 'id="workspace" hidden' in page.text
                assert not re.search(r"<style| style=|<script(?![^>]+src=)| on\w+=", page.text)
            assert http.get(path, headers={"Authorization": "Bearer invalid"}).content == page.content
            for bad in ({"Host": "localhost"}, {"Origin": "null"}, {"Origin": "https://example.org"}):
                assert http.get(path, headers=bad).status_code == 404
            assert http.post(path, json={"action": "list"}).status_code == 404
        for path in ("/api", TODAY, TRACKER, PRACTICE, "/agent.db", "/data/master_resume.yaml", "/.env", "/desk.js",
                     "/site/", "/site.html", "/practice.html", "/%2e%2e/agent.db", "/?key=" + TEST_KEY):
            assert http.get(path).status_code == 404
        assert http.post("/api", json={"action": "list"}).status_code == 404
        assert http.post("/api/unknown", json={}).status_code == 404
    assert TEST_KEY not in caplog.text and "Ada Example" not in caplog.text


@pytest.mark.parametrize("api,action,other", [(PRACTICE, "next", "list"), (TRACKER, "list", "next"),
                                             (TODAY, "list", "next")])
def test_api_access_and_action_isolation(database, config, add, api, action, other):
    add(1, now=datetime.now(UTC))
    with client(database, config) as http:
        payload = {"action": action}
        for missing in ("Origin", "Authorization", "Content-Type"):
            request = http.build_request("POST", api, json=payload)
            del request.headers[missing]
            response = http.send(request)
            assert response.status_code == 403
            protected(response)
        for bad in ({"Origin": "null"}, {"Origin": "https://example.org"}, {"Host": "example.org"},
                    {"Host": f"localhost:{http.base_url.port}"}, {"Origin": str(http.base_url) + "/wrong"},
                    {"Authorization": ""}, {"Authorization": "Bearer invalid"}, {"Content-Type": "text/plain"}):
            response = http.post(api, headers=bad, json=payload)
            assert response.status_code == 403
            protected(response)
        for name in ("Authorization", "Origin", "Host", "Content-Type"):
            request = http.build_request("POST", api, json=payload)
            if name == "Host":  # h11 rejects a second Host before sending the request.
                request.headers[name] = request.headers[name] + ", example.org"
            else:
                request.headers = httpx.Headers([*request.headers.multi_items(), (name, request.headers[name])])
            assert http.send(request).status_code == 403
        for invalid in ([], {"action": "unknown"}, {"action": "pass", "id": 2**65}, {"action": other},
                        {"action": action, "extra": "x" * 16384}):
            assert http.post(api, json=invalid).status_code == 400
        assert http.post(api, content=b"{", headers={"Content-Type": "application/json"}).status_code == 400
        with connect_db(database, read_only=True) as db:
            assert db.execute("SELECT count(*) FROM blind_reviews").fetchone() == (0,)
        response = http.post(api, json=payload)
        assert response.status_code == 200
        protected(response)
        actions = {PRACTICE: "rate", TRACKER: "log", TODAY: "detail"}
        for endpoint in actions.keys() - {api}:
            assert http.post(endpoint, json=dict(action=actions[api], id=1, work=8, fit=7,
                                                 urls="https://example.org/1")).status_code == 400


def practice(http, action, **fields):
    response = http.post(PRACTICE, json=dict(action=action, **fields))
    assert response.status_code == 200
    # Owner-entered ratings are needed for History and Edit. No model fields, even nested.
    assert not re.search(r'agent_|NEVER_DISPLAY|never-display|holdout|"train"|"split"|"group"|sampling|'
                         r'"(?:model|score\w*|track|work_alignment|resume_fit|criteria_version|slot)"', response.text)
    return response.json()


def test_restart_midway_through_a_review(database, config, add):
    for i in (1, 2):
        add(i, raw=POST.format(i), now=datetime.now(UTC))
    with client(database, config) as http:
        job = practice(http, "next")["item"]["id"]
        first = practice(http, "rate", id=job, work=8, fit=7)["check"]
        saved = practice(http, "answer", id=job, verdict="partial", **first)
    with client(database, config) as http:
        assert practice(http, "pending")["check"] == saved["check"]
        data = practice(http, "next")
        assert data["stats"]["rated"] == 1 and data["stats"]["pending"] == 2
        assert data["item"]["id"] != job


@pytest.mark.parametrize("decision", ["rate", "pass"])
def test_blind_on_both_apis_until_rating_or_pass(database, config, add, sample_data, monkeypatch, decision):
    add(1, fit=6, work=3, raw=POST.format(1), now=datetime.now(UTC))
    with connect_db(database) as db:
        applications.index_link(db, 1, "https://example.org/1")
    shutil.copy(sample_data / "master_resume.yaml", database.parent / "master_resume.yaml")
    monkeypatch.setattr(reviews, "employer_page", lambda path, job: SimpleNamespace(status="active", destination=job.url))
    with client(database, config) as http:
        job = practice(http, "next")["item"]
        assert set(job) == {"id", "title", "company", "location", "url", "sections"}
        assert practice(http, "employer", id=1)["url"] == job["url"]
        logged = http.post(TRACKER, json={"action": "log", "urls": job["url"]}).json()
        for board in (logged, http.post(TRACKER, json={"action": "list"}).json()):
            entry, = board["jobs"]
            assert entry["applied"] and entry["ref"] == "1"
            assert entry["work"] is entry["fit"] is None
        result = practice(http, decision, id=1, work=9, fit=8)
        entry, = http.post(TRACKER, json={"action": "list"}).json()["jobs"]
        assert (entry["work"], entry["fit"]) == (3, 6)
        if decision == "rate":
            row, = practice(http, "history")["history"]
            assert (row["work"], row["fit"]) == (9, 8)
            original = practice(http, "open", id=1)["original"]
            assert original == [9, 8, ""]
            practice(http, "edit", id=1, work=8, fit=9, original=original)
            check = result["check"]
            assert check == practice(http, "manual", id=1)["check"] == practice(http, "pending")["check"]
            fact = practice(http, "evidence", id=1, **check)["options"][0][0]
            practice(http, "answer", id=1, verdict="partial", evidence=fact, **check)
        else:
            assert not practice(http, "history")["history"]


def test_pending_practice_scores_also_hidden_from_board_rates(database, add, config):
    now = datetime.now(UTC)
    add(1, fit=6, work=3, now=now)
    with client(database, config) as http:
        practice(http, "next")
        with connect_db(database) as db:
            db.execute("INSERT INTO picks VALUES (1,?,'da',1,NULL,?,?)",
                       (str(now.date()), SCORE_REVISION, now.isoformat()))
        report = http.post(TRACKER, json={"action": "list"}).json()
        assert report["jobs"][0]["work"] is report["jobs"][0]["fit"] is None
        detail = http.post(TRACKER, json=dict(action="detail", ref="1")).json()
        assert not detail["why"] and not detail["gaps"] and detail["work"] is detail["fit"] is None
        assert "NEVER_DISPLAY" not in json.dumps(detail)
        scores = [row["label"] for row in report["stats"]["rates"] if row["section"] in ("Shown by work", "Shown by fit")]
        assert scores == ["unknown", "unknown"]


def test_authenticated_dashboard_and_cli(database, config, suggestions, monkeypatch):
    with client(database, config) as http:
        assert http.post(TRACKER, json={"action": "rate"}).status_code == 400
        snapshot = http.post(TRACKER, json={"action": "list"}).json()
        assert snapshot["zone"] == "America/Los_Angeles" and len(snapshot["contacts"]) == 2
        lead = next(p for p in snapshot["contacts"] if p["profile"] == suggestions.profile)
        assert http.post(TRACKER, json={"action": "draft", "ref": "1", "id": lead["id"]}).status_code == 400
        request = dict(action="outreach", id=lead["id"], version=lead["version"], value="contacted",
                       channel="email", receipt="abc-12345")
        for _ in range(2):
            result = http.post(TRACKER, json=request)
            assert result.status_code == 200 and result.json()["stats"]["totals"]["Contacted"] == 1
    seen = []
    monkeypatch.setattr(web, "foreground", lambda db, cfg, grant: seen.append((db, cfg, grant.port)))
    assert main(["--data-dir", str(database.parent), "outreach"]) == 0
    assert seen == [(database, Path("config.yaml"), 8791)]


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for_site(database):
    until = time.monotonic() + 5
    while time.monotonic() < until:
        try:
            grant = web.access(database)
        except FileNotFoundError:
            pass
        else:
            if web._running(grant):
                return grant
        time.sleep(0.01)
    pytest.fail("Local site did not become ready")


@pytest.fixture
def pipeline(database, config, monkeypatch):
    for name, value in (("BOT_TOKEN", "test"), ("OWNER_ID", "42"), ("DAILY_CHANNEL_ID", "13"),
                        ("BOARD_CHANNEL_ID", "24"), ("REVIEW_CHANNEL_ID", "35")):
        monkeypatch.setenv("DISCORD_" + name, value)
    return SimpleNamespace(db=database, config=config, schedule=SimpleNamespace(zone=UTC))


def test_cli_service_switch_only_affects_practice(database, config, pipeline, monkeypatch, capsys, caplog):
    args = ["--data-dir", str(database.parent), "reviews", "--interface"]
    calls = []

    async def tick(pipeline, settings, once):
        assert (settings.owner_id, settings.channel_id, settings.board_channel_id) == (42, 13, 24)
        calls.append(settings.review_channel_id)
        if not once:
            assert wait_for_site(database) == web.access(database)
            with httpx.Client(trust_env=False) as http:
                assert http.get(grant.address()).status_code == 200
        return True

    monkeypatch.setattr(service, "_run", tick)
    assert main([*args, "web", "--port", str(free_port())]) == 0
    grant = web.access(database)
    assert web._file(database).stat().st_mode & 0o777 == 0o600
    assert main([*args, "web"]) == 0
    assert capsys.readouterr().out.count(grant.address()) == 2 and grant.token not in repr(grant)
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", grant.port))
        occupied.listen()
        assert service.run_service(pipeline, once=True)
        assert "unavailable" not in caplog.text
    assert service.run_service(pipeline, once=False)
    assert main([*args, "discord"]) == 0
    assert web.access(database) == web.Access(grant.port, grant.token, "discord")
    assert service.run_service(pipeline, once=False)
    assert calls == [None, None, 35]
    assert grant.token not in caplog.text


def test_first_service_start_creates_private_key_and_keeps_discord(database, pipeline, monkeypatch):
    monkeypatch.setattr(web, "DEFAULT_PORT", free_port())

    async def tick(pipeline, settings, once):
        assert settings.review_channel_id == 35
        if once:
            assert not web._file(database).exists()
        else:
            grant = wait_for_site(database)
            assert grant.port == web.DEFAULT_PORT and grant.interface == "discord"
            assert len(grant.token) == 43 and web._file(database).stat().st_mode & 0o777 == 0o600
        return True

    monkeypatch.setattr(service, "_run", tick)
    assert service.run_service(pipeline, once=True)
    assert service.run_service(pipeline, once=False)
    with web.SiteServer(database, pipeline.config, web.access(database)):
        pass  # Listener was closed before the service returned.


def test_upgrade_private_access_and_atomic_port_change(database, config, monkeypatch):
    path = web._file(database)
    old = {"token": "a"*43, "port": free_port()}
    path.write_text(json.dumps(old))
    path.chmod(0o644)
    assert web.access(database).interface == "web"
    with web.service_site(database, config, once=False) as selected:
        assert selected and wait_for_site(database) == web.Access(old["port"], old["token"], "web")
    assert json.loads(path.read_text()) == {**old, "interface": "web"}
    assert path.stat().st_mode & 0o777 == 0o600
    new = web.ensure_access(database, port=12345)
    assert new == web.Access(12345, old["token"], "web")
    assert web.ensure_access(database, "discord").token == new.token
    before = set(path.parent.iterdir())

    def interrupted(source, target):
        assert target == path and source.parent == path.parent
        assert source.stat().st_mode & 0o777 == 0o600
        raise OSError("interrupted")

    monkeypatch.setattr(web.os, "replace", interrupted)
    with pytest.raises(OSError, match="interrupted"):
        web.ensure_access(database, "web")
    assert web.access(database) == web.Access(12345, old["token"], "discord")
    assert set(path.parent.iterdir()) == before


def test_concurrent_first_use_has_one_key(database):
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert len(set(pool.map(web.ensure_access, [database]*8))) == 1


def test_background_busy_port_retries_and_continues_nightly_work(database, pipeline, monkeypatch, caplog):
    assert web.RETRY_SECONDS == 60
    monkeypatch.setattr(web, "RETRY_SECONDS", 0.03)
    server = web.SiteServer
    failures = []
    retry = Event()
    work = []

    def listen(*args):
        try:
            return server(*args)
        except OSError:
            failures.append(1)
            if len(failures) >= 2:
                retry.set()
            raise

    async def nightly(deliver, report):
        work.append("search")
        await deliver(datetime.now(UTC))
        await report("today", "healthy", None)
        return True

    async def bot():
        async def sent(*args):
            work.append("discord")
        return SimpleNamespace(send_daily=sent, send_health=sent)

    async def run(pipeline, settings, once):
        assert settings.review_channel_id is None
        assert retry.wait(5)
        assert await service._tick(pipeline, bot, True)
        assert work == ["search", "discord", "discord"]
        occupied.close()
        assert wait_for_site(database) == grant
        return True

    pipeline.tick = nightly
    monkeypatch.setattr(web, "SiteServer", listen)
    monkeypatch.setattr(service, "_run", run)
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        grant = web.ensure_access(database, "web", occupied.getsockname()[1])
        assert service.run_service(pipeline, once=False)
    assert caplog.text.count("Local site unavailable") == 1 and grant.token not in caplog.text
    with server(database, pipeline.config, grant):
        pass


def test_broken_site_does_not_block_service_or_shutdown(database, pipeline, monkeypatch, caplog):
    attempted = Event()

    def broken(*args):
        attempted.set()
        raise RuntimeError("private posting")

    async def tick(pipeline, settings, once):
        assert attempted.wait(5) and settings.review_channel_id == 35
        return True

    monkeypatch.setattr(service, "_run", tick)
    monkeypatch.setattr(web, "SiteServer", broken)
    start = time.monotonic()
    assert service.run_service(pipeline, once=False)
    assert time.monotonic() - start < 5
    assert "private posting" not in caplog.text and "unavailable" in caplog.text


def test_site_link_prints_without_starting_or_opening_database(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(web, "SiteServer", lambda *a: pytest.fail("unexpected listener"))
    args = ["--data-dir", str(tmp_path), "site", "--link"]
    assert main(args) == 0
    database = tmp_path / "agent.db"
    grant = web.access(database)
    assert grant.port == 8791 and not database.exists()
    assert main(args) == 0
    assert capsys.readouterr().out.splitlines() == [grant.address()] * 2


def test_site_terminal_start_reuses_key_and_port(database, monkeypatch, capsys):
    grant = web.ensure_access(database, "discord", free_port())
    served = []

    def serve(server):
        served.append((server.server_address, server.token))
        raise KeyboardInterrupt

    monkeypatch.setattr(web.SiteServer, "serve_forever", serve)
    assert main(["--data-dir", str(database.parent), "site"]) == 0
    assert served == [(("127.0.0.1", grant.port), grant.token)]
    assert grant.address() in capsys.readouterr().out and web.access(database) == grant


def test_site_running_and_aliases(database, config, capsys):
    grant = web.ensure_access(database, "web", free_port())
    with client(database, config, grant):
        for command in (["site"], ["outreach"], ["reviews", "--web"]):
            assert main(["--data-dir", str(database.parent), *command]) == 0
            assert capsys.readouterr().out.strip() == grant.address()
    assert web.access(database) == grant


def test_unrelated_listener_never_gets_key(database, config, capsys, monkeypatch):
    grant = web.ensure_access(database, port=free_port())
    probes = []

    def probe(request):
        probes.append(str(request.headers))
        request._send(200, {}, proof="wrong")

    monkeypatch.setattr(web._Handler, "do_HEAD", probe)
    with client(database, config, web.Access(grant.port, "different")):
        assert main(["--data-dir", str(database.parent), "site"]) == 1
    output = capsys.readouterr()
    assert "in use" in output.err and not output.out
    assert probes and grant.token not in str(probes) + output.err and "Authorization" not in str(probes)


def test_demo_default_port_random_key_and_cleanup(tmp_path, monkeypatch):
    grants = []
    locations = []

    def started(database, config, grant, *, demo):
        assert demo and config.is_file() and database.is_file()
        grants.append(grant)
        locations.append(database.parent)

    monkeypatch.setattr(web, "foreground", started)
    for _ in range(2):
        assert main(["--data-dir", str(tmp_path / "ignored"), "site", "--demo"]) == 0
    assert [g.port for g in grants] == [8793, 8793] and grants[0].token != grants[1].token
    assert not any(folder.exists() for folder in locations) and not list(tmp_path.iterdir())


# Install the guard before importing the command, including its transitive imports.
# CPython doesn't emit an audit event for stat, so cover that separately as well.
_AUDIT = r"""
import json, os, sys
events = []
def audit(name, args):
    if name in ("open", "sqlite3.connect", "os.mkdir", "stat"):
        value = args[0]
        if isinstance(value, int):
            return
        path = os.path.abspath(os.fsdecode(value).removeprefix("file:").split("?")[0])
        if name != "stat" or set(path.split(os.sep)) & {"data", "owner-data", ".env"}:
            events.append([name, path])
    elif name == "socket.connect":
        address = args[1]
        events.append([name, address])
        if address[0] != "127.0.0.1":
            raise PermissionError("outside connection")
    elif name == "subprocess.Popen":
        events.append([name, str(args[0])])
        raise PermissionError("child process")
sys.addaudithook(audit)
def guarded(fn):
    def check(path, *args, **kwargs):
        audit("stat", (path,))
        return fn(path, *args, **kwargs)
    return check
os.stat = guarded(os.stat)
os.lstat = guarded(os.lstat)
try:
    from jobagent.cli import main
    sys.exit(main())
finally:
    with open("events.json", "w") as handle:
        json.dump(events, handle)
"""


def test_demo_subprocess_isolation_and_fictional_actions(tmp_path, sample_data):
    port = free_port()
    env = dict(os.environ, MONID_API_KEY="fake-monid", EXA_API_KEY="fake-exa", OPENAI_API_KEY="fake-model",
               HEADCOUNT_LABS_API_KEY="fake-source", JOBAGENT_MODEL_PATH="fake-model.gguf",
               JOBAGENT_FOLLOWUP_DAYS="0", TMPDIR=str(tmp_path),
               PYTHONPATH=os.pathsep.join((str(sample_data.parent / "src"), os.getenv("PYTHONPATH", ""))))
    command = [sys.executable, "-u", "-c", _AUDIT, "--data-dir", "owner-data", "site", "--demo",
               "--config", ".env", "--port", str(port)]
    with subprocess.Popen(command, cwd=tmp_path, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        try:
            assert "Demo" in proc.stdout.readline()
            link = urlsplit(proc.stdout.readline().strip())
            assert link.hostname == "127.0.0.1" and link.port == port and len(link.fragment) == 43
            origin = f"http://127.0.0.1:{port}"
            headers = {"Origin": origin, "Authorization": "Bearer " + link.fragment}
            with httpx.Client(base_url=origin, headers=headers, trust_env=False) as http:
                for page in PAGES:
                    body = http.get(page).text
                    assert re.search(r'<strong id="demo"\s*>Demo</strong>', body) and link.fragment not in body
                board = http.post(TRACKER, json={"action": "list"}).json()
                jobs = board["jobs"]
                assert len([j for j in jobs if j["shown"] == board["today"] and j["tier"] == "main"]) == 3
                assert any(j["tier"] == "main" and j["shown"] < board["today"] and not j["applied"] for j in jobs)
                assert any(j["tier"] == "stretch" for j in jobs)
                assert len({j["state"] for j in jobs if j["applied"]}) >= 3
                assert any(p["dueNow"] and p["name"] for p in board["contacts"])
                assert {"due", "fresh", "talking", "void", "archive"} <= {j["group"] for j in jobs}
                assert {"person", "reach"} == {j["next"]["kind"] for j in jobs if j["group"] == "due"}
                assert {"accepted", "rejected", "withdrawn"} <= {j["state"] for j in jobs if j["final"]}
                assert any(j["skipped"] for j in jobs)
                assert board["stats"]["totals"]["No reply for 3 months"] == 1
                lead = next(p for p in board["contacts"] if p["job_id"] == 1 and p["available"] and p["email"])
                assert lead["profile"] and lead["email"].endswith(".example.com")
                data = dict(ref=str(lead["job_id"]), id=lead["id"])
                research = http.post(TRACKER, json=dict(action="research", **data)).json()
                assert "Demo" in research["notice"] and lead["name"] in research["notice"]
                assert http.post(TRACKER, json=dict(action="draft", **data)).status_code == 400
                responses = [board, research]

                def today(action, **values):
                    result = http.post(TODAY, json=dict(action=action, **values))
                    assert result.status_code == 200
                    responses.append(result.json())
                    return responses[-1]

                assert len(today("list")["picks"]) == 3
                assert today("detail", id=1)["people"][0]["x"]
                assert not today("detail", id=2)["people"][0]["email"]
                assert not today("detail", id=3)["people"]
                today("add", id=3, name="Example Person", email="person@example.org",
                      profile="https://www.linkedin.com/in/example-person")
                person = today("detail", id=3)["people"][0]
                assert person["profile"].startswith("https://example.org/")
                today("edit", id=3, contact=person["id"], version=person["version"], field="x", value="@example")
                person = today("detail", id=3)["people"][0]
                assert person["x"] == "example"
                today("contacted", id=3, contact=person["id"], version=person["version"], channel="X",
                      receipt="demo-contact")
                for action in ("applied", "later", "skip"):
                    saved = today(action, id=1, receipt="demo-" + action, reason="pay")
                    today("undo", id=1, receipt=saved["undo"])
                for action in ("research", "draft", "log", "next"):
                    assert http.post(TODAY, json={"action": action}).status_code == 400
                assert http.post(TRACKER, json={"action": "log", "urls": "https://outside.invalid/jobs/1"}).status_code == 400
                def update(action, **payload):
                    response = http.post(TRACKER, json=dict(action=action, **payload))
                    assert response.is_success, response.text
                    responses.append(response.json())
                    return responses[-1]

                assert update("badge")["due"] == 2
                assert update("detail", ref="15")["people"][0]["email"]
                due = next(j for j in jobs if j["ref"] == "15")
                assert update("snooze", ref="15", version=due["version"], receipt="demo-snooze")["due"] == 1
                update("undo", receipt="demo-snooze")
                accepted = next(j for j in jobs if j["state"] == "accepted")
                reopened = update("reopen", ref=accepted["ref"], version=accepted["version"], receipt="demo-reopen")
                latest = next(j for j in reopened["jobs"] if j["ref"] == accepted["ref"])
                update("stage", ref=latest["ref"], version=latest["version"], value="interview", receipt="demo-screen")
                assert practice(http, "history")["history"]
                pending = practice(http, "pending")
                assert practice(http, "evidence", id=pending["item"]["id"], **pending["check"])["options"]
                seen = set()
                responses.append(pending)
                for _ in range(3):
                    item = practice(http, "next")["item"]
                    employer = practice(http, "employer", id=item["id"])
                    assert employer["status"] == "active" and employer["url"] == item["url"]
                    responses.extend([item, employer])
                    seen.add(item["id"])
                    practice(http, "pass", id=item["id"])
                assert len(seen) == 3
                for url in re.findall(r'https?://[^"]+', json.dumps(responses)):
                    assert urlsplit(url).hostname in {"example.org", "example.com"}
                assert "fake-" not in json.dumps(responses)
        finally:
            if proc.poll() is None:
                proc.terminate()  # Background test groups can inherit an ignored SIGINT.
            try:
                _, errors = proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                raise
    assert proc.returncode == 0 and not errors, errors
    events = json.loads((tmp_path / "events.json").read_text())
    assert any(name == "open" for name, _ in events)
    databases = {Path(value) for name, value in events if name == "sqlite3.connect"}
    assert len(databases) == 1
    database, = databases
    assert database.parent.parent == tmp_path and not database.parent.exists()
    for name, value in events:
        assert name != "subprocess.Popen"
        if name == "socket.connect":
            assert value[0] == "127.0.0.1"
        else:
            assert not {"data", "owner-data", ".env"}.intersection(Path(value).parts), (name, value)


def test_serve_once_never_starts_listener(database, sample_data, pipeline, monkeypatch):
    async def check(pipeline, settings, once):
        assert once
        return True

    monkeypatch.setattr(service, "_run", check)
    monkeypatch.setattr(web, "SiteServer", lambda *a: pytest.fail("unexpected listener"))
    assert main(["--data-dir", str(database.parent), "serve", "--once", "--boards",
                 str(sample_data / "public_boards.yaml"), "--config", str(pipeline.config)]) == 0
    assert not web._file(database).exists()


def test_invalid_settings_do_not_rotate_key_or_prevent_daily_work(database, pipeline, monkeypatch, caplog):
    path = web._file(database)
    invalid = json.dumps({"token": "secret-to-preserve", "port": 101, "interface": "unknown"})
    path.write_text(invalid)

    async def tick(pipeline, settings, once):
        assert settings.owner_id == 42 and settings.channel_id == 13
        return True

    monkeypatch.setattr(service, "_run", tick)
    assert service.run_service(pipeline, once=False)
    assert "unavailable" in caplog.text and "secret-to-preserve" not in caplog.text
    assert path.read_text() == invalid


def test_site_navigation_legacy_fragment_and_shared_details(database, config):
    with client(database, config) as http:
        before = http.get("/board#first-visit", follow_redirects=False)
        assert before.status_code == 302 and before.headers["location"] == "/applied"
        protected(before)
        assert http.get("/board", headers={"Host": "localhost"}).status_code == 404
        for route in ("/applied", "/archive"):
            linked = http.get(route + "?job=123")
            protected(linked)
            assert linked.content == http.get(route).content
            for query in ("?job=0", "?job=-3", "?job=123&other=4", "?key=secret"):
                assert http.get(route + query).status_code == 404
        for asset in ("/tracker.js", "/tracker.css"):
            assert http.get(asset).status_code == 404
        for route in PAGES:
            html = http.get(route).text
            assert 'href="/board"' not in html
            assert re.findall(r'<a href="([^"]+)"><svg', html) == list(PAGES)
            if route not in ("/", "/practice"):
                assert '<script defer src="/tracking.js">' in html
                assert html.index("/today.js") < html.index("/tracking.js")
                assert 'id="dialog"' in html and 'id="groups"' in html
        assert "Open Applied" in http.get("/").text


def test_tracking_detail_edit_and_two_tabs(database, config, suggestions):
    with client(database, config) as http:
        def send(action, **data):
            response = http.post(TRACKER, json=dict(action=action, **data))
            assert response.is_success, response.text
            return response.json()

        send("log", urls="https://example.org/job/77")
        first = send("detail", ref="1")
        assert first["sections"] and first["history"][0]["state"] == "applied"
        assert first["method"] == "pick"
        send("add", ref="1", version=first["version"], name="<New Person>", receipt="add-person")
        stale = send("stage", ref="1", version=first["version"], value="rejected", receipt="stale-stage")
        assert stale["changed"] and not stale["jobs"][0]["final"]
        job = send("detail", ref="1")
        person = job["people"][0]
        assert person["name"] == "<New Person>"
        send("edit", ref="1", contact=person["id"], version=job["version"], contactVersion=person["version"],
             field="email", value="example@example.org", receipt="edit-person")
        job = send("detail", ref="1")
        assert job["people"][0]["email"] == "example@example.org"
        send("contacted", ref="1", contact=person["id"], version=job["version"],
             contactVersion=job["people"][0]["version"], channel="X", receipt="contact-x")
        latest = send("list")
        assert next(c for c in latest["contacts"] if c["id"] == person["id"])["channel"] == "X"
        assert "sections" not in latest["jobs"][0]


def site_script(page, check, *, wide=False, search="", boot="", **fixtures):
    """Run the site's real renderers against local response data, without browser packages."""
    if not shutil.which("node"):
        pytest.skip("Node is needed to exercise browser scripts")
    env = r"""
    const assert = require("node:assert/strict"), nodes = {};
    const window = {scrollY:0, scrollTo(x,y){this.scrollY=y;}, addEventListener(){}};
    const screen = {matches:isWide, addEventListener(event,fn){this[event]=fn;}};
    globalThis.matchMedia = () => screen;
    const setTimeout = () => 0;
    const intervals = new Map(), setInterval = (fn, ms) => intervals.set(ms, fn);
    const settle = () => new Promise(resolve => setImmediate(resolve));
    const ResizeObserver = class {observe(){}};
    const innerHeight=900, getComputedStyle=()=>({position:"sticky"});
    function element(tag) {
      return {tag, hidden:false, children:[], value:"", scrollTop:0, dataset:{},
        style:{setProperty(){}}, classList:{toggle(){}}, addEventListener(){},
        get isConnected(){return this===document.body || !!this.parentElement?.isConnected;},
        get textContent(){return this.label ?? this.children.map(textContent).join("");},
        set textContent(text){this.label=text;},
        getAttribute(k){return this[k];},
        append(...items) {
          for (const child of items) {
            if (child && typeof child === "object") {
              if (child.parentElement) child.remove();
              child.parentElement=this;
            }
            this.children.push(child);
          }
        },
        remove(){this.parentElement.children=this.parentElement.children.filter(c=>c!==this);this.parentElement=null;},
        closest(cls){return "."+this.className === cls ? this : this.parentElement.closest(cls);},
        getBoundingClientRect(){return {top:-40};},
        scrollIntoView(){this.scrolled=true;},
        close(){this.open=false;},
        focus(opts){this.focusOptions=opts; document.activeElement=this;},
        get options(){return this.children;},
        add(item) {this.append(item);},
        setAttribute(k,v) {this[k]=v;},
        replaceChildren(...items) {
          for (const child of this.children) if (child?.parentElement) child.parentElement=null;
          this.children=[]; this.append(...items);
        }};
    }
    const document = {getElementById:id=>id==="open-job" ?
        findAll(nodes.board, "section").find(e=>e.id===id) : nodes[id] ??= element(id),
      body:element("body"), documentElement:element("html"), addEventListener(){},
      querySelectorAll(selector) {
        if (!selector.startsWith("#workspace")) return [];
        return ["button","a","summary","aside"].flatMap(tag=>findAll(nodes.workspace, tag));
      },
      querySelector(selector) {
        if (selector===".rail") return findAll(nodes.workspace,"aside")[0];
        if (selector===".brand .logo-tile") return {cloneNode:()=>element("svg")};
        if (selector===".board") return nodes.board;
        const active=this.activeElement;
        if (active && (selector.includes(active.tag+":focus") ||
            (selector.includes("#workspace :focus") && active.isConnected))) return active;
        return selector.includes("dialog[open]") && get("dialog").open ||
          selector.includes("details[open]") && findAll(nodes.workspace,"details").find(el=>el.open);
      },
      createElement:element, createElementNS:(_,name)=>element(name)};
    const get = document.getElementById;
    document.body.append(get("workspace"));
    get("workspace").append(get("board"));
    get("board").append(get("lane"),get("detail"));
    get("lane").append(get("groups"),get("picks"),get("rows"),get("previous"),get("reverse"));
    get("color-menu").hidden=true;
    get("color-menu").querySelectorAll=()=>[Object.assign(element("button"),{value:"1",prepend(){}})];
    get("theme").prepend=()=>{};
    const localStorage={getItem:name=>startPage && name==="review-access" ? "demo" : null};
    function Option(text, value) {this.textContent=text; this.value=value;}
    function textContent(item) {
      if (item && typeof item==="object")
        return [item.tag ? item.label : item.textContent,...(item.children||[]).map(textContent)].join(" ");
      return String(item ?? "");
    }
    function findAll(item, tag) {
      return [...(item.tag === tag ? [item] : []), ...(item.children || []).flatMap(child => findAll(child, tag))];
    }
    const buttons = item => findAll(item, "button").map(node => textContent(node).trim());
    """
    assets = web._assets(True)
    source = "Object.assign(globalThis," + json.dumps(dict(
        fixtures, location=dict(pathname="/" + page, search=search, hash=""), isWide=wide, startPage=bool(boot))) + ");\n"
    source += env + assets["/site.js"][0].decode() + "\n" + boot + "\n" + assets["/today.js"][0].decode()
    if page:
        source += assets["/tracking.js"][0].decode()
    source += "\n(async () => {\n" + check + "\n})().catch(e=>{console.error(e);process.exitCode=1});"
    subprocess.run(["node"], input=source, text=True, check=True)


def test_idle_refresh_pauses_for_editors_and_open_controls():
    site_script("", """
        const editor = element("div");
        editor.isContentEditable = true;
        for (const item of [element("input"), element("textarea"), element("select"), editor]) {
          get("workspace").append(item);
          item.focus();
          assert.equal(site.idle(), false);
        }
        const disclosure = element("details"), summary = element("summary");
        get("workspace").append(disclosure);
        disclosure.append(summary);
        summary.focus();
        assert.equal(site.idle(), true);
        disclosure.open = true;
        assert.equal(site.idle(), false);
        disclosure.open = false;
        get("dialog").open = true;
        assert.equal(site.idle(), false);
        get("dialog").open = false;
        get("color-menu").hidden = false;
        assert.equal(site.idle(), false);
        get("color-menu").hidden = true;
        assert.equal(site.idle(), true);
        document.hidden = true;
        assert.equal(site.idle(), false);
    """)


def test_tracking_inline_details_and_slow_search(database):
    from jobagent import demo
    from jobagent.pipeline.filters import load_filter_policy
    policy = load_filter_policy(demo.seed(database))
    listing = demo.tracker(database, policy, dict(action="list"))
    details = {ref: demo.tracker(database, policy, dict(action="detail", ref=ref)) for ref in ("6", "15")}
    site_script("applied", """
        site.request = async q => details[q.ref];
        await loadTracking(fixture);
        assert.equal(get("open-job"), undefined);
        const row = openings[0].button;
        await row.onclick();
        assert.equal(get("open-job").parentElement, row.closest(".entry"));
        assert.equal(row["aria-expanded"], "true");
        await row.onclick();
        assert.equal(get("open-job"), undefined);
        assert.equal(document.activeElement, row);
        screen.matches = true;
        let resolve;
        site.request = q => q.ref === "6" ? new Promise(done=>resolve=done) : details[q.ref];
        nodes.search.value = "Harbor Paper";
        const pending = nodes.search.oninput();
        nodes.search.value = "Cedar Finch";
        await nodes.search.oninput();
        resolve(details["6"]);
        await pending;
        assert.equal(openRef, "15");
        assert.match(textContent(get("open-job")), /Cedar Finch/);
        assert.equal(findAll(nodes.board, "article").length, 1);
    """, fixture=listing, details=details)


@pytest.mark.parametrize("page", ["applied", "people", "archive", "outcomes"])
def test_tracking_script_renders_demo_without_network(database, page):
    from jobagent import demo
    from jobagent.pipeline.filters import load_filter_policy
    policy = load_filter_policy(demo.seed(database))
    data = demo.tracker(database, policy, dict(action="list"))
    details = {ref: demo.tracker(database, policy, dict(action="detail", ref=ref))
               for ref in ("1", "7", "20", "21")}
    check = r"""
      await loadTracking(fixture);
      assert.equal(get("open-job"), undefined);
      const text = () => textContent(nodes.groups);
      assert.doesNotMatch(text(), /undefined|How did it end|No response|·|New from your inbox/);
      if (view !== "outcomes") {
        const submitted = view === "archive" ? "20" : "7";
        detail = details[submitted];
        const controls = trackedActions(jobs.get(submitted));
        const posting = controls.children[0];
        assert.equal(textContent(posting).trim(), "Open posting");
        assert.doesNotMatch(posting.className, /primary|apply/);
        const unsubmitted = view === "archive" ? "21" : "1";
        detail = details[unsubmitted];
        const apply = trackedActions(jobs.get(unsubmitted)).children[0];
        assert.equal(textContent(apply).trim(), detail.apply.label);
        assert.match(apply.className, /primary/);
      }
      if (view === "applied") {
        assert.match(text(), /Needs you.*Follow up with Leo.*Reach out to Noor.*In conversation.*Fresh.*The void.*Quiet since.*Moves to Rejected/);
        for (const job of jobs.values()) {
          if (job.group === "talking") {
            assert.ok(buttons(applicationRow(job)).includes("Got a reply"));
            assert.ok(stages(job).children.some(option => option.value === job.state));
          }
          if (job.group === "due") {
            const [,prompt,controls] = applicationRow(job).children[0].children;
            assert.match(textContent(prompt), /@example.com.*Copy email/);
            assert.doesNotMatch(textContent(controls), /@|Copy email/);
          }
        }
        openRef = "7";
        detail = details[openRef];
        assert.ok(buttons(expanded(jobs.get(openRef))).includes("Got a reply"));
        openRef = null;
        nodes.search.value="noor";
        nodes.search.oninput();
        assert.match(text(), /Cedar Finch/);
        assert.doesNotMatch(text(), /Harbor Paper/);
      }
      if (view === "archive") {
        assert.match(text(), /No reply for 3 months/);
        assert.match(text(), /Skipped, Pay/);
        assert.match(text(), /Got a reply/);
        assert.doesNotMatch(text(), /Undo/);
        const accepted = jobs.get("20");
        detail = details[accepted.ref];
        assert.deepEqual(archiveActions(accepted).map(node => textContent(node).trim()), ["Reopen"]);
        assert.ok(!buttons(trackedActions(accepted)).includes("Got a reply"));
        const entry = fixture.jobs.find(j=>j.final);
        for (let n=0; n<60; n++) fixture.jobs.push({...entry,ref:"test"+n});
        await loadTracking(fixture);
        assert.equal((text().match(/Reopen/g)||[]).length,50);
        assert.match(text(), /Next/);
      }
      if (view === "outcomes") {
        assert.match(text(), /People contacted.*Interviews.*Applications by week.*No reply for 3 months.*Rates/);
        assert.match(text(), /1 application came earlier.*Applied today.*Applied this week/);
        const bars = findAll(nodes.groups, "progress");
        assert.equal(bars.length, 12);
        assert.ok(bars.some(b => b.value === 0));
        assert.match(text(), /\d+ of \d+\s+\d+\.\d%/);
        render();
        assert.match(text(), /Breakdown/);
      }
      if (view === "people") {
        assert.match(text(), /Leo Placeholder.*Update.*Give feedback.*Follow up today.*Copy email.*X/);
        assert.doesNotMatch(text(), /Noor Mockup/);
      }
    """
    site_script(page, check, fixture=data, details=details)
