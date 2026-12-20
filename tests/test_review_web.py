from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
import json
import shutil
import socket
from threading import Thread
from types import SimpleNamespace

import httpx
import pytest

from jobagent import review_web as web, service
from jobagent.cli import main
from jobagent.db import connect_db
from jobagent.pipeline import annotations, reviews
from jobagent.pipeline.review_desk import respond
from test_annotations import POST
from test_reviews import add, config


@pytest.fixture
def act(database, config):
    def call(action, **args):
        return respond(database, config, {"action": action, **args})
    return call


def test_resume_discord_queue_across_dates_and_keep_rating_blind(database, add, config, act):
    now = datetime.now(UTC)
    for i in range(1, 9):
        add(i, raw=POST.format(i), fit=7, now=now, age=2)
    earlier = reviews.batch(database, config, now=now-timedelta(days=1))
    for item in earlier:
        reviews.link(database, item.job_id, 1000+item.slot)
    reviews.record(database, earlier[0].job_id, 7, 6)
    reviews.record(database, earlier[1].job_id)
    with connect_db(database) as db:
        db.execute("INSERT INTO card_ratings VALUES(?,9,5,'yesterday',8,6)", (earlier[2].job_id,))
        db.execute("UPDATE jobs SET raw_text='new text after the draw'")
    assert act("pending")["item"]["id"] == earlier[0].job_id
    with ThreadPoolExecutor(max_workers=3) as pool:
        answers = list(pool.map(lambda _: act("next"), range(3)))
    assert answers[0] == answers[1] == answers[2]
    payload = answers[0]
    post = payload["item"]
    assert post["id"] == earlier[3].job_id and post["url"] == earlier[3].url
    assert set(post) == {"id", "company", "location", "title", "url", "sections"}
    assert [s["kind"] for s in post["sections"]] == ["duty", "required", "preferred"]
    assert post["sections"][0]["lines"][0].startswith("Design product")
    assert post["sections"][-1]["lines"][-1].endswith("Python.")
    assert payload["stats"]["rated"] == payload["stats"]["passed"] == 1
    assert all(s not in json.dumps(payload) for s in ("agent_", "NEVER_DISPLAY", "holdout", "split", "resume-"))
    assert act("pass", id=post["id"])["stats"]["rated"] == 1
    assert act("next")["item"]["id"] == earlier[4].job_id
    assert reviews.by_message(database, 1004).passed


def test_save_edit_and_export_preserve_frozen_text_and_application_state(database, add, act):
    raw = "Responsibilities\n" + "General analysis for the team. " * 600 + "\nBenefits\nLast line at end."
    add(1, raw=raw, now=datetime.now(UTC))
    assert "Last line at end." in json.dumps(act("next"))
    with pytest.raises(ValueError):
        act("rate", id=1, work=9, fit=11)
    with pytest.raises(ValueError):
        act("rate", id=1, work=True, fit=7)
    assert act("rate", id=1, work=9, fit=7, note="  Test  ")["check"] is None
    assert act("next")["item"] is None
    original = list(act("open", id=1)["original"])
    assert original == [9, 7, "Test"]
    for action in ("rate", "pass"):
        with pytest.raises(ValueError, match="Already reviewed"):
            act(action, id=1, work=1, fit=2)
    act("edit", id=1, original=original, work=10, fit=8)
    with pytest.raises(ValueError, match="changed"):
        act("edit", id=1, original=original, work=6, fit=4)
    with pytest.raises(ValueError, match="No clear requirements"):
        act("manual", id=1)
    history = act("history")["history"]
    assert len(history) == 1 and history[0]["fit"] == 8 and history[0]["work"] == 10
    exported = [r for split in ("train", "holdout") for r in reviews.export(database, split)]
    assert len(exported) == 1 and exported[0]["raw_text"] == raw and exported[0]["resume_fit"] == 8
    with connect_db(database, read_only=True) as db:
        for table in ("picks", "stretch_picks", "job_scores", "feedback", "runs", "application_links", "card_ratings"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def test_optional_checks_resume_correct_reject_stale_and_keep_link(database, add, act, sample_data):
    add(1, raw=POST.format(1), now=datetime.now(UTC))
    act("next")
    q = act("rate", id=1, work=9, fit=7)["check"]
    assert q == act("pending")["check"] and not q["linked"] and q["kind"] == "required"
    assert act("next")["item"] is None
    with pytest.raises(ValueError, match="without a link"):
        act("evidence", id=1, **q)
    shutil.copy(sample_data/"master_resume.yaml", database.parent/"master_resume.yaml")
    fact = act("evidence", id=1, **q)["options"][0][0]
    assert fact not in json.dumps(act("pending"))
    with pytest.raises(ValueError):
        act("answer", id=1, **q, verdict="partial", evidence="made-up")
    following = act("answer", id=1, **q, verdict="partial", evidence=fact)
    assert following["stats"]["pending"] == 2 and following["check"]["position"] == 2
    with pytest.raises(ValueError, match="changed"):
        act("answer", id=1, **q, verdict="missing")
    last = act("answer", id=1, **following["check"], verdict="missing")["check"]
    assert last["kind"] == "preferred"
    assert act("answer", id=1, **last, verdict="skip")["stats"]["checked"] == 1
    assert act("pending")["check"] is None
    editable = act("manual", id=1)["check"]
    assert editable["linked"] and editable["answer"] == "partial"
    act("answer", id=1, **editable, verdict="supported", evidence="keep")
    assert annotations.panel(database, 1, position=1)["fact_hash"] == fact
    bad = act("manual", id=1)["check"]
    act("answer", id=1, **bad, verdict="irrelevant")
    assert act("manual", id=1)["check"]["requirement"] != bad["requirement"]
    assert reviews.answer(database, 1) == (9, 7, "")


def test_check_employer_only_on_request_and_exposure_during_read(database, add, act, monkeypatch):
    add(1, raw=POST.format(1), now=datetime.now(UTC))
    attempts = []
    def probe(path, item):
        attempts.append(item.job_id)
        return SimpleNamespace(destination=item.url, status="closed" if len(attempts) == 1 else "active")
    monkeypatch.setattr(reviews, "employer_page", probe)
    assert act("next")["item"]["url"] and not attempts
    assert not act("employer", id=1)["url"]
    assert act("employer", id=1)["url"] == "https://example.org/1"
    with connect_db(database) as db:
        db.execute("INSERT INTO card_ratings VALUES(1,9,5,'today',8,6)")
    assert "outside" in act("rate", id=1, work=9, fit=6)["saved"]
    assert act("history")["history"] == [] and act("pending")["check"] is None
    assert act("next")["item"] is None and attempts == [1, 1]


def test_web_can_continue_past_daily_target_and_stops_at_goal(add, act, monkeypatch):
    monkeypatch.setattr(reviews, "GOAL", 62)
    now = datetime.now(UTC)
    for i in range(1, 67):
        add(i, now=now)
    ids = set()
    for _ in range(62):
        key = act("next")["item"]["id"]
        assert key not in ids
        ids.add(key)
        assert act("rate", id=key, work=10, fit=7)["stats"]["rated"] == len(ids)
    assert act("next")["item"] is None


@contextmanager
def client(database, config):
    grant = web.Access(0, "synthetic-test-token")
    with web.DeskServer(database, config, grant) as server:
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


def test_loopback_permissions_and_packaged_assets(database, add, config):
    add(1, now=datetime.now(UTC))
    with client(database, config) as http:
        for path in ("/", "/desk.css", "/desk.js"):
            page = http.get(path)
            assert page.status_code == 200 and "synthetic-test-token" not in page.text
            assert page.headers["Cache-Control"] == "no-store"
            assert "frame-ancestors 'none'" in page.headers["Content-Security-Policy"]
        for path in ("/api", "/agent.db", "/data/master_resume.yaml", "/.env"):
            assert http.get(path).status_code == 404
        for bad in ({"Origin": "null"}, {"Origin": "https://example.org"}, {"Host": "example.org"},
                    {"Authorization": ""}, {"Authorization": "Bearer invalid"}, {"Content-Type": "text/plain"}):
            r = http.post("/api", headers=bad, json={"action": "next"})
            assert r.status_code == 403 and "Access-Control-Allow-Origin" not in r.headers
        for invalid in ([], {"action": "unknown"}, {"action": "pass", "id": 2**65}, {"action": "x"*17000}):
            assert http.post("/api", json=invalid).status_code == 400
        with connect_db(database, read_only=True) as db:
            assert db.execute("SELECT count(*) FROM blind_reviews").fetchone() == (0,)


def test_restart_midway_through_a_review(database, config, add):
    for i in (1, 2):
        add(i, raw=POST.format(i), now=datetime.now(UTC))
    with client(database, config) as http:
        job = http.post("/api", json={"action":"next"}).json()["item"]["id"]
        first = http.post("/api", json=dict(action="rate", id=job, work=8, fit=7)).json()["check"]
        saved = http.post("/api", json=dict(action="answer", id=job, verdict="partial", **first)).json()
    with client(database, config) as http:
        assert http.post("/api", json={"action":"pending"}).json()["check"] == saved["check"]
        data = http.post("/api", json={"action":"next"}).json()
        assert data["stats"]["rated"] == 1 and data["stats"]["pending"] == 2
        assert data["item"]["id"] != job


def test_cli_service_switch_only_affects_practice(database, config, monkeypatch, capsys, caplog):
    for name, value in (("BOT_TOKEN", "test"), ("OWNER_ID", "42"), ("DAILY_CHANNEL_ID", "13"),
                        ("BOARD_CHANNEL_ID", "24"), ("REVIEW_CHANNEL_ID", "35")):
        monkeypatch.setenv("DISCORD_" + name, value)
    args = ["--data-dir", str(database.parent), "reviews", "--interface"]
    pipeline = SimpleNamespace(db=database, config=config, schedule=SimpleNamespace(zone=UTC))
    calls = []
    async def tick(pipeline, settings, once):
        assert (settings.owner_id, settings.channel_id, settings.board_channel_id) == (42, 13, 24)
        calls.append(settings.review_channel_id)
        if len(calls) == 3:
            with httpx.Client(trust_env=False) as http:
                assert http.get(grant.address()).status_code == 200
        return True
    monkeypatch.setattr(service, "_run", tick)
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        port = str(occupied.getsockname()[1])
        assert main([*args, "web", "--port", port]) == 0
        grant = web.access(database)
        assert web._file(database).stat().st_mode & 0o777 == 0o600
        assert main([*args, "web"]) == 0
        assert capsys.readouterr().out.count(grant.address()) == 2 and grant.token not in repr(grant)
        assert service.run_service(pipeline, once=True)
        assert "unavailable" not in caplog.text
        assert service.run_service(pipeline, once=False)
        assert "unavailable" in caplog.text and grant.token not in caplog.text
    assert service.run_service(pipeline, once=False)
    assert main([*args, "discord"]) == 0 and not web._file(database).exists()
    assert service.run_service(pipeline, once=False)
    assert calls == [None, None, None, 35]
