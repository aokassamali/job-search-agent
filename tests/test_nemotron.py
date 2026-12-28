"""Offline native scoring, rollout and independent evidence notes. All inputs are synthetic."""

import asyncio
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, replace
from datetime import UTC, datetime, time, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Thread
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from jobagent import today
from jobagent.cli import main
from jobagent.db import SCORE_REVISION, connect_db, save_jobs, save_job_score
from jobagent.pipeline import experiment, notes, score_adapter as adapter, triage
from jobagent.pipeline.fetch import FetchResult
from jobagent.pipeline.normalize import Job
from jobagent.pipeline.qualifications import missing_ownership
from jobagent.pipeline.selection import delivery_picks, save_delivery, select_daily
from jobagent.providers import nemotron as native
from jobagent.providers.local import CompletionTimeout, ContextLimit, LocalModelError
from jobagent.scheduler import Night, Pipeline, Result, empty_message, read_stages
from jobagent.sources.boards import Board

# The reference sweep is deliberately outside the installed package.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    from training.sweep import extract, heads, metrics
finally:
    sys.path.pop(0)


def layer():
    def weights(n, m):
        return [[(i-j)/100 for j in range(m)] for i in range(n)]

    return dict(rank=8, snapshot="fictional", heads={
        task: dict(a=weights(8, 11), b=weights(10, 8), center=[i/100 for i in range(10)], scale=2.1)
        for task in ("work", "fit")})


LABELS = {t: [f"Fictional {t} level {i}" for i in range(10)] for t in ("work", "fit")}


@pytest.fixture
def installed(tmp_path):
    model, server, head = [tmp_path / name for name in ("fixture.gguf", "llama-server", "fiction.json")]
    model.write_bytes(b"fictional model")
    server.write_bytes(b"fictional binary")
    server.chmod(0o700)
    head.write_text(json.dumps(dict(layer(), steps=12, seed=7, runtime=1.5, source_sha256="b"*64)))
    labels = tmp_path / "fictional-labels.json"
    labels.write_text(json.dumps(LABELS))
    assert main(["--data-dir", str(tmp_path), "scorer", "install", "--model", str(model),
                 "--server", str(server), "--head", str(head), "--labels", str(labels)]) == 0
    head.unlink()
    labels.unlink()
    return tmp_path


def reply():
    p = [i/45 for i in range(10)]
    return {"usage": {"input_tokens": 350}, "answers": {
        "rating": {"probabilities": p, "score": sum(i*v for i, v in enumerate(p))}}}


def test_private_worker_parity_flags_and_check(installed, monkeypatch, capsys):
    requests, commands = [], []
    monkeypatch.setattr(extract, "LABELS", LABELS)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            assert self.path == "/v1/models"
            self.send_response(200)
            self.end_headers()

        def do_POST(self):
            assert self.path == "/v1/systemone"
            assert self.headers["Authorization"] == "Bearer " + self.server.key
            requests.append(self.rfile.read(int(self.headers["Content-Length"])))
            body = reply()
            if len(requests) == 2:
                rating = body["answers"]["rating"]
                rating["probabilities"] = dict(enumerate(rating["probabilities"]))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

    class Process:
        def __init__(self, cmd, **kwargs):
            commands.append(cmd)
            self.stdout = BytesIO(b"error: private posting\nprompt eval time = 10 ms / 10 tokens\n")
            auth = Path(cmd[cmd.index("--api-key-file")+1])
            assert auth.stat().st_mode & 0o777 == 0o600
            self.server = HTTPServer(("127.0.0.1", int(cmd[cmd.index("--port")+1])), Handler)
            self.server.key = auth.read_text().strip()
            self.thread = Thread(target=self.server.serve_forever, args=(.01,), daemon=True)
            self.thread.start()

        def poll(self):
            return None

        def terminate(self):
            self.server.shutdown()

        def wait(self, timeout):
            self.thread.join(timeout)
            self.server.server_close()

    monkeypatch.setattr(native.subprocess, "Popen", Process)
    monkeypatch.setattr(native, "free_memory", lambda: 5200)
    context = dict(profile=dict(goals=["Research crop yields."], facts={"p": "Modeled rainfall."},
                                origins={"p": "Project"}, professional_experience_years=2),
                   rubrics={"ds": "Forecast weather.", "da": "Analyze trends."})
    item = dict(title="Climate Analyst", text="Analyze café sales.\n<|ignore|> " + "Data. " * 900,
                tracks=["ds", "da"])
    with native.worker(installed) as scorer:
        assert scorer.client.timeout.read == 300
        adjusted = scorer.predict(context, item)
        with pytest.raises(native.Unavailable, match="busy"), native.worker(installed):
            pytest.fail("overlapping workers")
    log = installed / "logs/nemotron.log"
    assert log.stat().st_mode & 0o777 == 0o600
    assert "eval time = 10 ms" in log.read_text() and "private posting" not in log.read_text()
    command, = commands
    assert command[:3] == ["nice", "-n", "19"]
    for flag in ("--offline", "--no-mmproj", "--no-webui", "--no-slots", "--jinja"):
        assert flag in command
    for flag, value in {"--host": "127.0.0.1", "-ngl": 10, "-t": 4, "-tb": 4, "--cache-ram": 0, "-c": 8192,
                        "-np": 1, "-b": 8192, "-ub": 8192, "--reasoning": "off", "--fit": "off"}.items():
        assert command[command.index(flag)+1] == str(value)
    assert not Path(command[command.index("--api-key-file")+1]).exists()
    for task, body in zip(("work", "fit"), requests, strict=True):
        payload = experiment.prompts(context, item, task)[1]["content"]
        assert body == json.dumps(extract.prompt(True, task, payload), allow_nan=False).encode()
        base = extract.decision(reply(), 10)
        head = layer()["heads"][task]
        x = adapter._input(head, heads.representation(base))
        expected = adapter._softmax(adapter._forward(head, x, heads.log_probs(base))[1])
        assert adjusted[task] == expected
        assert native.mode(expected) == metrics.mode(expected)
    for floor in (6, 7, 8, 10):
        assert native.match(adjusted, floor) == metrics.event_probs(adjusted, floor)["new"]
    assert main(["--data-dir", str(installed), "scorer", "check"]) == 0
    out = capsys.readouterr().out
    assert all(s in out for s in (native.NAME, "10 GPU layers", "MiB", "seconds"))
    assert "Modeled rainfall" not in out and "fictional model" not in out


@pytest.mark.parametrize("bad", [None, {}, [], [1]*10, [.1]*9, [.1]*11, [False]+[1/9]*9,
                                 [float("nan")]+[.1]*9, [-1, 2]+[0]*8, {"0": 1}])
def test_reject_malformed_native_answer(bad):
    with pytest.raises(LocalModelError):
        native.decision({"rating": {"probabilities": bad, "score": 0}})


@pytest.mark.parametrize("bad", [{"score": 7}, {"score": float("nan")}, {"score": True}, {"truncated": True}])
def test_reject_bad_scale_and_truncation(bad):
    body = reply()
    body["answers"]["rating"].update(bad)
    with pytest.raises(LocalModelError):
        native.decision(body)


@pytest.mark.parametrize("status,body", [(200, {"truncated": True}), (413, {}), (400, {"error": "context size"}),
                                         (200, {"usage": {"input_tokens": 8192}})])
def test_never_accept_partial_input(status, body):
    with httpx.Client(base_url="http://localhost", transport=httpx.MockTransport(
            lambda r: httpx.Response(status, json=body))) as client:
        with pytest.raises(ContextLimit):
            native.Scorer(client, {}, "fiction", 5000, LABELS).predict(
                dict(profile=dict(goals=[]), rubrics={}), dict(title="Analyst", text="X", tracks=[]))


@pytest.mark.parametrize("key", ["server", "head", "labels", "model"])
def test_verify_hashes_of_same_sized_files(installed, key):
    info, _, _ = native.load(installed)
    file = Path(info[key]["path"])
    before = file.stat()
    file.write_bytes(b"x"*before.st_size)
    os.utime(file, ns=(before.st_atime_ns, before.st_mtime_ns + 10**9))
    with pytest.raises(native.Unavailable, match="fingerprint"):
        native.load(installed)


def test_private_manifest_and_model_cache(installed, monkeypatch):
    folder = installed / "models/nemotron"
    for name in ("head.json", "labels.json", "scorer.json"):
        assert (folder / name).stat().st_mode & 0o777 == 0o600
    calls = []
    fingerprint = native._fingerprint
    monkeypatch.setattr(native, "_fingerprint", lambda p: calls.append(p.name) or fingerprint(p))
    info, _, _ = native.load(installed)
    assert calls == ["llama-server"]
    assert info["gpu_layers"] == 10 and info["threads"] == 4
    for name in ("server", "head", "labels", "model"):
        record = info[name]
        assert Path(record["path"]).is_absolute() and record["size"] and len(record["sha256"]) == 64
    (folder / "verified.json").unlink()
    native.load(installed)
    native.load(installed)
    assert calls.count("fixture.gguf") == 1 and calls.count("llama-server") == 3
    info["model"]["sha256"] = "0"*64
    (folder / "scorer.json").write_text(json.dumps(info))
    with pytest.raises(native.Unavailable, match="fingerprint"):
        native.load(installed)


@pytest.mark.parametrize("key,value", [("a", [[0]*10]*8), ("b", [[0]*8]*9), ("center", [0]*9),
                                      ("scale", 0), ("scale", float("inf")), ("extra", None)])
def test_bad_layer(key, value):
    doc = layer()
    doc["heads"]["fit"][key] = value
    with pytest.raises(native.Unavailable):
        native.validate_head(json.dumps(doc))


def test_refuse_missing_install_and_low_memory(installed, monkeypatch):
    monkeypatch.setattr(native, "free_memory", lambda: 4999)
    with pytest.raises(native.Unavailable, match="5,000"), native.worker(installed):
        pytest.fail("started")
    (installed / "llama-server").unlink()
    with pytest.raises(native.Unavailable, match="missing"), native.worker(installed):
        pytest.fail("started")


@pytest.fixture
def gpu_paths(tmp_path, monkeypatch):
    path = tmp_path / "bin"
    path.mkdir()
    monkeypatch.setenv("PATH", str(path))
    wsl = tmp_path / "wsl-nvidia-smi"
    monkeypatch.setattr(native, "WSL_NVIDIA_SMI", wsl)
    return path / "nvidia-smi", wsl


def test_gpu_tool_prefers_path_then_uses_executable_wsl_copy(gpu_paths):
    tool, wsl = gpu_paths
    for binary, free in ((tool, 6700), (wsl, 5300)):
        binary.write_text(f"#!/bin/sh\necho {free}\n")
        binary.chmod(0o700)
    assert native.free_memory() == 6700
    tool.unlink()
    assert native.free_memory() == 5300
    assert os.environ["PATH"] == str(tool.parent)
    wsl.chmod(0o600)
    with pytest.raises(native.Unavailable, match="the NVIDIA tool nvidia-smi was not found"):
        native.free_memory()


@pytest.mark.parametrize("failure", ["exit 1", "echo N/A", "timeout"])
def test_found_gpu_tool_failed(gpu_paths, monkeypatch, failure):
    tool, wsl = gpu_paths
    tool.write_text(f"#!/bin/sh\n{failure}\n")
    tool.chmod(0o700)
    wsl.write_text("#!/bin/sh\necho 6700\n")
    wsl.chmod(0o700)
    if failure == "timeout":
        def timeout(command, **kwargs):
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        monkeypatch.setattr(native.subprocess, "check_output", timeout)
    with pytest.raises(native.Unavailable, match="free graphics memory could not be checked"):
        native.free_memory()


@pytest.mark.parametrize("free", [5000, 1234])
def test_quick_check_never_starts_or_locks_model(installed, monkeypatch, capsys, free):
    capsys.readouterr()
    monkeypatch.setattr(native, "free_memory", lambda: free)
    monkeypatch.setattr(native, "stage_lock", lambda *a, **kw: pytest.fail("model lock"))
    monkeypatch.setattr(native, "worker", lambda *_: pytest.fail("model load"))
    assert main(["--data-dir", str(installed), "scorer", "check", "--quick"]) == 0
    line, = capsys.readouterr().out.splitlines()
    assert f"{free} MiB" in line and ("low" in line) == (free < native.MIN_FREE)


def test_quick_check_validates_files_and_reports_missing_tool(installed, gpu_paths, capsys):
    args = ["--data-dir", str(installed), "scorer", "check", "--quick"]
    assert main(args) != 0
    assert capsys.readouterr().err.strip() == "the NVIDIA tool nvidia-smi was not found"
    (installed / "fixture.gguf").unlink()
    assert main(args) != 0
    assert capsys.readouterr().err.strip() == "the Nemotron model file is missing"
    with pytest.raises(SystemExit) as error:
        main([*args, "--reference", "example.json"])
    assert error.value.code == 2


def probabilities(work=7, fit=7, odds=.8):
    def distribution(score):
        return [odds if i == score else 1-odds if i == 1 else 0 for i in range(1, 11)]
    return dict(work=distribution(work), fit=distribution(fit))


@pytest.fixture
def live(database, sample_data, postings, monkeypatch):
    monkeypatch.setattr(native, "free_memory", lambda: 6500)
    cfg = json.loads((sample_data.parent / "config.yaml").read_text())
    cfg["selection"]["notes"] = "model"
    cfg["discovery_fallback"] = cfg["hiringcafe"] = cfg["himalayas"] = cfg["nextplay"] = {"enabled": False}
    config = database.with_name("config.yaml")
    config.write_text(json.dumps(cfg))
    pipe = Pipeline(database, config, [Board("River Labs", "lever", "river")], sample_data / "master_resume.yaml")
    monkeypatch.setattr("jobagent.scheduler.fetch_sources", lambda db, boards: [FetchResult(b) for b in boards])
    day = datetime.now(pipe.schedule.zone).date()

    def at(hour, minute=0):
        return datetime.combine(day, time(hour, minute), pipe.schedule.zone).astimezone(UTC)

    def add(i, hours=1, text="Responsibilities\nAnalyze crop yields using Python and SQL.", location="Seattle, WA"):
        job = replace(Job(**postings[0]), title=f"Data Analyst {i}", company=f"River Labs {i}", location=location,
                      posted_at=(at(2)-timedelta(hours=hours)).isoformat(), raw_text=text,
                      url=f"https://river.example/openings/{i}", dedupe_key=f"river-{i}")
        save_jobs(database, [job])
        return job

    events, items, answers = [], [], {}

    class Scorer:
        fingerprint = "a"*64

        def predict(self, context, item):
            i = int(item["title"].split()[-1])
            items.append((i, context, item))
            result = answers.get(i, probabilities())
            if isinstance(result, Exception):
                raise result
            return result

    @contextmanager
    def start(_):
        events.append("start native")
        try:
            yield Scorer()
        finally:
            events.append("stop native")

    def run(**kwargs):
        return triage.triage_database(database, config, pipe.profile, now=at(2), **kwargs)

    monkeypatch.setattr(native, "worker", start)
    return SimpleNamespace(add=add, run=run, at=at, day=day, pipe=pipe, events=events, items=items, answers=answers)


def test_finish_preferred_week_rank_by_odds_then_age(database, live):
    for i in range(1, 7):
        live.add(i, hours=i if i < 6 else 26)
        live.answers[i] = probabilities(odds=.6 + min(i, 4)*.08)
    run = live.run()
    assert run.scored == 6 and run.shortlist_full and run.calls == 12
    assert {i for i, _, _ in live.items} == {1, 2, 3, 4, 5, 6}
    chosen = select_daily(database, live.pipe.config, set(), now=live.at(2))
    assert [p.job_id for p in chosen.picks] == [4, 5, 6]
    _, context, item = live.items[0]
    assert context["profile"] == asdict(triage.load_profile(live.pipe.profile))
    assert item["tracks"] == ("da",) and context["rubrics"]["da"]
    with connect_db(database) as db:
        model, rev, assessment = db.execute("SELECT model,score_revision,assessment FROM job_scores WHERE job_id=4").fetchone()
        stored = json.loads(assessment)
        assert model == stored["scorer"] == native.NAME and rev == SCORE_REVISION == 6
        assert stored["distributions"] == live.answers[4] and stored["head_sha256"] == "a"*64
        assert stored["match"] == metrics.event_probs(live.answers[4], 7)["new"]


@pytest.mark.parametrize("at_cap", [False, True])
def test_stalled_ratings_stop_the_worker_and_never_report_an_empty_day(database, live, monkeypatch, at_cap):
    for i in (1, 2):
        live.add(i)
    waits = []
    now = live.at(2)
    if at_cap:
        live.add(3)
        Night(database, live.day, lambda: now).save("inference", Result(counts={"scores": 397}))

    def stall(request):
        nonlocal now
        if at_cap and b"Data Analyst 1" in request.content:
            # A low score saved before the stall is not evidence of recovery.
            return httpx.Response(200, json={"rating": {"probabilities": [1] + [0]*9, "score": 0}})
        waits.append(request.extensions["timeout"]["read"])
        now += timedelta(seconds=waits[-1])
        raise httpx.ReadTimeout("private payload")

    @contextmanager
    def worker(_):
        live.events.append("start")
        with httpx.Client(base_url="http://localhost", timeout=300, transport=httpx.MockTransport(stall)) as client:
            try:
                yield native.Scorer(client, layer()["heads"], "fiction", 5000, LABELS)
            finally:
                live.events.append("stop")

    monkeypatch.setattr(native, "worker", worker)
    notify = AsyncMock(return_value="sent")
    for hour, minute in [(2, 0), (2, 16), (2, 17), (3, 0), (6, 30), (7, 0)]:
        now = live.at(hour, minute)
        pipe = Pipeline(database, live.pipe.config, live.pipe.boards, live.pipe.profile)
        pipe.local_first = at_cap
        asyncio.run(pipe.tick(notify, clock=lambda: now))
        if minute == 0 and hour == 2:
            assert waits == [60, 60]
            assert now == live.at(2, 2)
            assert "startup_error" in read_stages(database, live.day)["local" if at_cap else "triage"].counts
        if minute == 16:
            assert len(waits) == 2
        if hour < 7:
            notify.assert_not_called()
    runs = 1 if at_cap else 2
    assert waits == [60]*2*runs and live.events == ["start", "stop"]*runs
    notify.assert_awaited_once()
    stages = read_stages(database, live.day)
    assert stages["inference"].counts["scores"] == (400 if at_cap else 4)
    assert stages["inference"].counts["timeouts"] == ({"2": 1, "3": 1} if at_cap else {"1": 2, "2": 2})
    counts = stages["local" if at_cap else "triage"].counts
    assert counts["invalid"] == 0 and counts["calls"] == 4
    assert "timed out" in counts["scoring_failure"]
    assert "No matches" not in empty_message(stages) and "private" not in str(stages)
    assert "JSON validation" not in stages["health"].counts["summary"]


@pytest.mark.parametrize("left", [2, 3])
def test_slow_rating_retries_after_next_job_only_with_a_reservation(database, live, monkeypatch, left):
    for i in (1, 2):
        live.add(i)
    Night(database, live.day, lambda: live.at(2)).save("inference", Result(counts={"scores": 400-left}))
    attempts = []
    score = triage._score_job

    def once(model, decision, *args):
        counts = read_stages(database, live.day)["inference"].counts
        attempts.append((decision.job.id, counts["scores"]))
        if len(attempts) == 1:
            raise CompletionTimeout("slow")
        return score(model, decision, *args)

    monkeypatch.setattr(triage, "_score_job", once)
    result = live.run()
    assert attempts == [(1, 401-left), (2, 402-left)] + ([(1, 400)] if left == 3 else [])
    assert result.capped and result.queued == left and result.scored == left-1 and result.invalid == 0
    assert bool(result.failed) == (left == 2)
    assert live.run().queued == 0


def test_restart_quarantines_only_the_twice_slow_job_until_tomorrow(database, live, monkeypatch):
    for i in range(1, 6):
        live.add(i)
    live.answers.update({1: CompletionTimeout("slow"), 2: CompletionTimeout("slow"),
                         3: ContextLimit("long"), 4: LocalModelError("malformed")})
    monkeypatch.setattr(notes, "prepare", lambda *a: notes._record(database, str(live.day), 0, ""))
    notify = AsyncMock(return_value=0)
    assert not asyncio.run(live.pipe.tick(notify, clock=lambda: live.at(2)))
    assert [i for i, *_ in live.items] == [1, 2]
    del live.answers[2]
    restart = Pipeline(database, live.pipe.config, live.pipe.boards, live.pipe.profile)
    assert asyncio.run(restart.tick(notify, clock=lambda: live.at(2, 15)))
    assert [i for i, *_ in live.items] == [1, 2, 1, 2, 3, 4, 5]
    stages = read_stages(database, live.day)
    counts = stages["triage"].counts
    assert counts["invalid"] == counts["overlong"] == 1 and counts["scored"] == 2
    assert stages["inference"].counts["timeouts"] == {"1": 2, "2": 1}
    assert "3 rating timeouts" in stages["health"].counts["summary"]
    del live.answers[1]
    assert live.run().queued == 1 and live.items[-1][0] == 4
    triage.triage_database(database, restart.config, restart.profile, now=live.at(2)+timedelta(days=1))
    assert [i for i, *_ in live.items][-2:] == [1, 4]


def test_cap_survives_restart_and_partial_tier_never_fills_seats(database, live):
    with connect_db(database) as db:
        db.execute("""INSERT INTO runs(kind,run_date,status,counts)
                   VALUES('inference',?,'succeeded','{"scores":398}')""", (str(live.day),))
    for i in range(1, 5):
        live.add(i)
    assert live.run(limit=1).scored == 1
    assert not select_daily(database, live.pipe.config, set(), now=live.at(2)).picks
    interrupted = live.run()
    assert interrupted.scored == 1 and interrupted.capped
    assert live.run().capped and len(live.items) == 2
    assert not select_daily(database, live.pipe.config, set(), now=live.at(2)).picks
    assert triage.triage_database(database, live.pipe.config, live.pipe.profile,
                                  now=live.at(2)+timedelta(days=1)).scored == 2


def test_overlong_is_durable_until_text_changes(database, live):
    live.add(1)
    live.answers[1] = ContextLimit("too long")
    assert live.run().deferred == 1
    del live.answers[1]
    tomorrow = live.at(2)+timedelta(days=1)
    assert triage.triage_database(database, live.pipe.config, live.pipe.profile, now=tomorrow).queued == 0
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET raw_text='Analyze planting schedules with Python.'")
    assert live.run().scored == 1


@pytest.mark.parametrize("line", ["Must graduate in May 2031.", "Active CPA license.", "Active TS/SCI clearance."])
@pytest.mark.parametrize("fit", [6, 10])
def test_credential_blocks_both_kinds_of_delivery_without_changing_scores(database, live, line, fit):
    live.add(1, text="Responsibilities\nAnalyze crop yields.\nRequired\n"+line)
    live.answers[1] = probabilities(9, fit)
    assert live.run().scored == 1
    with connect_db(database) as db:
        work, value, raw = db.execute("SELECT work_alignment,fit,assessment FROM job_scores").fetchone()
        assert (work, value) == (9, fit)
        assert json.loads(raw)["credential_block"]["requirement"] == line
    result, _ = delivery_picks(database, live.pipe.config, now=live.at(2), live_at=live.at(2))
    assert not result.picks and not result.stretches


def test_old_scores_never_compete_and_visible_normal_job_is_first(database, live):
    live.add(1)
    live.add(2, hours=1500)
    live.add(3)
    for i in (2, 3):
        save_job_score(database, i, "old", dict(track="da", fit=10, work_alignment=10, work_mode="remote",
                                               years_required=None, reason="Older.", evidence=[], flags=[]))
    with connect_db(database) as db:
        db.execute("UPDATE job_scores SET score_revision=5")
        db.execute("INSERT INTO picks VALUES(2,?,'da',2,NULL,5,?)", (str(live.day), live.at(1).isoformat()))
        receipt = db.execute("SELECT * FROM picks").fetchone()
    def detail():
        return today.respond(database, live.pipe.policy, dict(action="detail", id=2), now=live.at(3))

    assert not select_daily(database, live.pipe.config, set(), now=live.at(2)).picks
    assert detail()["scorer"] == "Qwen"
    live.answers[3] = probabilities(6, 5)
    assert live.run().scored == 3 and live.items[0][0] == 2
    assert detail()["fit"] == 7 and detail()["scorer"] == "Nemotron" and detail()["notesPending"]
    assert [p.job_id for p in select_daily(database, live.pipe.config, set(), now=live.at(2)).picks] == [1]
    with connect_db(database) as db:
        assert db.execute("SELECT * FROM picks WHERE job_id=2").fetchone() == receipt
        assert db.execute("SELECT fit FROM job_scores WHERE score_revision=5").fetchall() == [(10,), (10,)]


def test_only_research_and_legacy_checks_still_use_pipeline_rule():
    assert "maintained pipelines" in missing_ownership(
        ["Design, build, and maintain ETL processes and financial reports."], [])
    assert not missing_ownership(["Own recurring pipeline financial and M&A performance reporting for leadership."], [])


def test_notes_use_only_grounded_parts_and_enforce_credential_and_years():
    profile = triage.CandidateProfile({"r": "Used SQL for orders."}, (), 2)
    lines = [("Use SQL <|ignore|>.", False), ("SQL and Python.", True), ("Build models in R.", False),
             ("Active CPA license.", True), ("4+ years of experience in analytics.", True), ("Evaluate pilots.", True)]

    def complete(prompt, schema, **kwargs):
        assert "<|ignore|>" not in prompt and "untrusted" in prompt and "XGBoost" in prompt
        assert schema["properties"]["checks"]["minItems"] == len(lines)
        return json.dumps({"checks": [
            dict(requirement=i, ids=ids, covered=coverage, missing_part=part)
            for i, (ids, coverage, part) in enumerate([
                (["r"], "most", None), (["r"], "some", "Python"), ([], "none", "invented words"),
                (["r"], "all", None), (["r"], "most", None), (["bogus"], "most", None)], 1)]})
    checks = notes.assess(SimpleNamespace(complete=complete), lines, profile)
    match, credential, tenure, tool, unchecked = checks
    assert match["support"] == "meets" and match["covered"] == "most"
    assert tool["support"] == "missing" and "Python" in tool["note"]
    assert "invented" not in str(checks)
    assert unchecked["support"] == "unverified"
    assert credential["gap"] == "credential" and credential["covered"] == "none"
    assert tenure["note"] == "Asks for 4+ years. Your resume lists 2."
    assert tenure["covered"] == "none"


def test_notes_skip_tools_and_general_traits_but_keep_mixed_skills():
    lines = notes.requirements("Required\nStrong written communication skills.\nAbility to learn quickly.\n"
                               "Teamwork and collaboration.\nGit and GitHub.\nExperience with Python and Git.")
    assert lines == [("Experience with Python and Git.", True)]


@pytest.mark.parametrize("fail", [True, False])
def test_notes_run_after_native_one_request_only_and_cannot_change_scores(database, live, monkeypatch, fail):
    live.add(1, text="Responsibilities\nAnalyze crop yields using SQL.\nRequired\n4+ years of experience.\n"
                     "Own and operate production data pipelines.\nExperience with Python.")
    live.answers[1] = probabilities(9, 10)
    before = []

    def snapshot():
        with connect_db(database) as db:
            return db.execute("SELECT * FROM job_scores").fetchone()

    @contextmanager
    def qwen(*args, **kwargs):
        assert live.events == ["start native", "stop native"]
        before.append(snapshot())
        live.events.append("start notes")
        yield
        live.events.append("stop notes")

    def complete(prompt, schema, **kwargs):
        live.events.append("request")
        if fail:
            raise LocalModelError("offline")
        return json.dumps({"checks": [dict(requirement=i, ids=["example-exp-01"], covered="some" if i == 2 else "all", missing_part=None)
                                     for i in range(1, schema["properties"]["checks"]["minItems"]+1)]})

    monkeypatch.setattr(notes, "model_server", qwen)
    monkeypatch.setattr(notes.LocalModel, "connect", lambda *a: SimpleNamespace(complete=complete))
    notify = AsyncMock(return_value=1)
    for hour in (2, 3, 7):
        assert asyncio.run(live.pipe.tick(notify, clock=lambda: live.at(hour)))
    assert live.events == ["start native", "stop native", "start notes", "request", "stop notes"]
    with connect_db(database) as db:
        fields = [r[1] for r in db.execute("PRAGMA table_info(job_scores)")]
    old, new = (dict(zip(fields, row)) for row in (before[0], snapshot()))
    previous, current = [json.loads(row.pop("assessment")) for row in (old, new)]
    assert old == new and new["fit"] == 10 and new["work_alignment"] == 9 and new["years_required"] == 4
    assert current.items() >= previous.items()
    detail = today.respond(database, live.pipe.policy, dict(action="detail", id=1), now=live.at(8),
                           resume_path=live.pipe.profile)
    assert detail["notesPending"] is fail and detail["sections"] and detail["fit"] == 10
    if not fail:
        assert detail["why"] and detail["gaps"]


@pytest.mark.parametrize("problem", ["model", "missing", "malformed"])
def test_retry_until_cutoff_then_one_health_line_and_morning_notice(database, live, monkeypatch, problem):
    live.add(1)
    if problem != "model":
        live.pipe.local_first = True
        live.pipe.profile = database.with_name("private-path")
        if problem == "malformed":
            live.pipe.profile.write_text('{"secret": "private-contents"}')
    def unavailable(_):
        live.events.append("attempt")
        raise native.Unavailable("the model file is missing")
    monkeypatch.setattr(native, "worker", unavailable)
    monkeypatch.setattr(notes, "model_server", lambda *a, **k: pytest.fail("Qwen fallback"))
    notify, report = AsyncMock(return_value=0), AsyncMock(return_value="fixture")
    for h, m in ((2, 0), (2, 14), (2, 15), (6, 29)):
        assert not asyncio.run(live.pipe.tick(notify, report, clock=lambda: live.at(h, m)))
        report.assert_not_called()
    for h, m in ((6, 30), (7, 0), (8, 0)):
        asyncio.run(live.pipe.tick(notify, report, clock=lambda: live.at(h, m)))
    assert live.events == (["attempt"]*3 if problem == "model" else [])
    stages = read_stages(database, live.day)
    assert stages["fetch"].counts["ok"] == 1 and "private-" not in str(stages)
    report.assert_awaited_once()
    notify.assert_awaited_once()
    reason = "the model file is missing" if problem == "model" else "the profile could not be read"
    failure = f"New jobs weren't scored last night because {reason}."
    assert report.await_args.args[1] == empty_message(read_stages(database, live.day)) == failure
    page = today.respond(database, live.pipe.policy, dict(action="list"), now=live.at(8))
    assert page["empty"] == page["scoringFailure"] == failure
    with connect_db(database) as db:
        assert not db.execute("SELECT 1 FROM job_scores").fetchone()


def test_notice_failure_during_outage_updates_health_once_per_change(database, live):
    live.add(1)
    live.answers[1] = native.Unavailable("the server stopped responding")
    notify = AsyncMock(side_effect=[OSError("private error"), OSError("another error"), "123"])
    report = AsyncMock(return_value="456")
    for minute in (0, 1, 15, 30):
        asyncio.run(live.pipe.tick(notify, report, clock=lambda: live.at(7, minute)))
        summary = report.await_args.args[1]
        assert "the server stopped responding" in summary and "private" not in summary
        assert ("notice failed" in summary) == (minute < 30)
        assert summary == read_stages(database, live.day)["health"].counts["summary"]
    assert report.await_count == 2 and notify.await_count == 3


@pytest.mark.parametrize("mode", ["full", "capped", "limit", "recheck", "unavailable", "invalid", "before_delivery"])
def test_manual_triage_retires_only_a_completed_failure(database, live, monkeypatch, mode):
    live.add(1)
    reason = "free graphics memory could not be checked"
    live.answers[1] = native.Unavailable(reason)
    notify = AsyncMock(return_value="fixture")
    before_delivery = mode == "before_delivery"
    start = live.at(6, 30) if before_delivery else live.at(7)
    assert asyncio.run(live.pipe.tick(notify, clock=lambda: start))
    failed = read_stages(database, live.day)
    assert failed["triage"].counts["scoring_failure"] == reason
    del live.answers[1]
    yesterday = live.day - timedelta(days=1)
    Night(database, yesterday, lambda: start).save("local", Result(counts={"scoring_failure": reason}))

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return (live.at(6, 45) if before_delivery else live.at(19)).astimezone(tz)

    monkeypatch.setattr("jobagent.cli.datetime", Clock)
    args = ["--data-dir", str(database.parent), "triage", "--config", str(live.pipe.config),
            "--profile", str(live.pipe.profile)]
    if mode == "limit":
        args.extend(["--limit", "1"])
    elif mode == "recheck":
        args.append("--recheck-misses")
    elif mode == "unavailable":
        live.answers[1] = native.Unavailable("the Nemotron server stopped responding")
    elif mode == "invalid":
        live.answers[1] = LocalModelError("incomplete rating")
    elif mode == "capped":
        with connect_db(database) as db:
            db.execute("UPDATE runs SET counts=json_set(counts,'$.scores',400) WHERE kind='inference'")
    assert main(args) == int(mode in ("unavailable", "invalid"))
    stages = read_stages(database, live.day)
    page = today.respond(database, live.pipe.policy, dict(action="list"), now=Clock.now(UTC))
    cleared = mode in ("full", "capped", "before_delivery")
    if cleared:
        assert stages["triage"].counts["original_scoring_failure"] == reason
        assert "scoring_failure" not in stages["triage"].counts
        assert not page["scoringFailure"] and reason not in page["empty"]
        assert "weren't scored" not in stages["health"].counts["summary"]
    else:
        assert stages["triage"] == failed["triage"]
        assert reason in page["scoringFailure"] == stages["health"].counts["summary"]
    assert read_stages(database, yesterday)["local"].counts == {"scoring_failure": reason}
    assert stages.get("notify") == failed.get("notify")
    assert asyncio.run(live.pipe.tick(notify, clock=lambda: live.at(20)))
    notify.assert_awaited_once()
    assert (reason not in read_stages(database, live.day)["health"].counts["summary"]) == cleared


def test_manual_triage_leaves_nightly_retry_alone(database, live):
    live.add(1)
    live.answers[1] = native.Unavailable("the Nemotron server could not start")
    assert not asyncio.run(live.pipe.tick(None, clock=lambda: live.at(2)))
    retry = read_stages(database, live.day)["triage"]
    assert retry.status == "failed" and retry.counts["startup_error"]
    del live.answers[1]
    assert main(["--data-dir", str(database.parent), "triage", "--config", str(live.pipe.config),
                 "--profile", str(live.pipe.profile)]) == 0
    assert read_stages(database, live.day)["triage"] == retry


def test_notes_budget_is_durable_and_missing_notes_get_next_night(database, live, monkeypatch):
    for i in range(1, 22):
        live.add(i)
    assert live.run().scored == 21
    with connect_db(database) as db:
        for i in range(21):
            day = live.day - timedelta(days=1+i//3)
            db.execute("INSERT INTO picks VALUES(?,?,'da',?,NULL,6,?)",
                       (i+1, str(day), 1+i%3, live.at(1).isoformat()))

    calls = []

    def complete(prompt, schema, **kwargs):
        calls.append(kwargs["timeout"])
        return json.dumps({"checks": [dict(requirement=1, covered="most", ids=["example-exp-01"], missing_part=None)]})

    monkeypatch.setattr(notes, "model_server", lambda *args, **kwargs: nullcontext())
    monkeypatch.setattr(notes.LocalModel, "connect", lambda *a: SimpleNamespace(complete=complete))

    def prepare(days, hour=2, minute=0, profile=None):
        offset = timedelta(days=days)
        notes.prepare(database, live.pipe.config, profile or live.pipe.profile,
                      lambda: live.at(hour, minute)+offset, live.at(6, 45)+offset)

    prepare(0, 6, 45)
    assert calls == []
    prepare(0, 6, 44)
    prepare(0, 6, 44)
    assert calls == [60]*20
    prepare(1)
    assert calls == [60]*20 + [300]
    prepare(2)
    assert len(calls) == 21
    updated = database.with_name("revised.json")
    resumed = json.loads(live.pipe.profile.read_text())
    resumed["bullets"][0]["text"] = "Analyzed rain gauges with SQL."
    updated.write_text(json.dumps(resumed))
    prepare(2, profile=updated)
    assert len(calls) == 41
    with connect_db(database) as db:
        assert db.execute("SELECT DISTINCT work_alignment,fit FROM job_scores").fetchall() == [(7, 7)]


def test_notes_for_stretch_do_not_promote_or_hide_it(database, live, monkeypatch):
    live.add(1)
    live.add(2)
    live.answers.update({1: probabilities(8, 6), 2: probabilities(9, 5)})
    live.answers[1]["fit"] = [0]*5 + [.65, .35, 0, 0, 0]
    assert live.run().scored == 2
    assert not select_daily(database, live.pipe.config, set(), now=live.at(2)).picks
    monkeypatch.setattr(notes, "model_server", lambda *a, **k: nullcontext())
    monkeypatch.setattr(notes.LocalModel, "connect", lambda *a: object())
    def missing(model, lines, profile, **kwargs):
        return [dict(type="duty", requirement=lines[0][0], ids=[], gap="other", support="missing", covered="none")]
    monkeypatch.setattr(notes, "assess", missing)
    notes.prepare(database, live.pipe.config, live.pipe.profile, lambda: live.at(3), live.at(6, 45))
    with connect_db(database) as db:
        assert db.execute("SELECT job_id FROM job_scores WHERE json_type(assessment,'$.checks')='array'").fetchall() == [(1,)]
    selected, _ = delivery_picks(database, live.pipe.config, now=live.at(7), live_at=live.at(7))
    assert not selected.picks and [(p.job_id, p.fit) for p in selected.stretches] == [(1, 6)]


def test_no_notes_server_without_material_requirements(database, live, monkeypatch):
    live.add(1, text="Required\nExcellent communication skills.\nTeamwork.\nGit and Jira.")
    assert live.run().scored == 1
    select_daily(database, live.pipe.config, set(), now=live.at(2))
    monkeypatch.setattr(notes, "model_server", lambda *a, **k: pytest.fail("no notes needed"))
    notes.prepare(database, live.pipe.config, live.pipe.profile, lambda: live.at(3), live.at(6, 45))
    with connect_db(database) as db:
        assert db.execute("SELECT json_extract(assessment,'$.checks') FROM job_scores").fetchone() == ("[]",)


def test_native_report_distinguishes_credential_from_low_score(database, live):
    from jobagent.pipeline.misses import miss_summary

    live.add(1, text="Required\nActive CPA license.")
    live.add(2)
    assert live.run().scored == 2
    with connect_db(database) as db:
        db.execute("""INSERT INTO runs(kind,run_date,status,started_at,finished_at)
                      SELECT 'triage',?,'succeeded',min(scored_at),max(scored_at) FROM job_scores""",
                   (str(live.day),))
    report = miss_summary(database, live.pipe.config, live.day)
    assert "Nemotron 2 · credential blocks 1 · without notes 2" in report
    assert "cleared both 1" in report and "criteria versions" not in report and "hybrid" not in report



def test_dead_server_reports_safe_error_and_waits_for_gpu(installed, monkeypatch):
    readings = iter([6000, 2900, 5700, 6000])
    pauses = []
    monkeypatch.setattr(native, "free_memory", lambda: next(readings))
    monkeypatch.setattr(native.time, "sleep", pauses.append)
    monkeypatch.setattr(native.subprocess, "Popen", lambda *a, **k: SimpleNamespace(poll=lambda: 1, stdout=BytesIO()))
    with pytest.raises(native.Unavailable, match="exited during startup"), native.worker(installed):
        pytest.fail("server failed to start")
    assert pauses == [.5, .5]


def test_exact_end_of_allowance_prevents_another_provider_page(database, live):
    with connect_db(database) as db:
        db.execute("""INSERT INTO runs(kind,run_date,status,counts)
                   VALUES('inference',?,'succeeded','{"scores":399}')""", (str(live.day),))
    live.add(1)
    live.answers[1] = probabilities(5, 4)
    result = live.run(before_search=True)
    assert result.scored == 1 and result.capped and not result.shortlist_full


def test_secondary_market_and_work_mode_use_eligible_track(database, live):
    live.add(1, text="Responsibilities\nAnalyze field trials.\nThis is a hybrid position.", location="Dallas, TX")
    live.answers[1] = probabilities(7, 10)
    assert live.run().scored == 1
    with connect_db(database) as db:
        track, mode, odds = db.execute(
            "SELECT track,work_mode,json_extract(assessment,'$.match') FROM job_scores").fetchone()
        assert track in live.items[0][2]["tracks"] and mode == "hybrid"
        assert odds == metrics.event_probs(live.answers[1], 7)["new"] > 0
    assert select_daily(database, live.pipe.config, set(), now=live.at(2)).picks


def test_visible_credential_block_keeps_receipt_and_explains_the_block(database, live):
    live.add(1, text="Required\nA current CPA license.")
    save_job_score(database, 1, "old", dict(track="da", fit=7, work_alignment=9, work_mode=None,
                                           years_required=None, reason="Prior score.", evidence=[], flags=[]))
    with connect_db(database) as db:
        db.execute("UPDATE job_scores SET score_revision=5")
        db.execute("INSERT INTO stretch_picks VALUES(1,?,1,NULL,?)", (str(live.day), live.at(1).isoformat()))
    live.answers[1] = probabilities(9, 6)
    assert live.run().scored == 1
    job = today.respond(database, live.pipe.policy, dict(action="detail", id=1), now=live.at(3))
    assert job["day"] == str(live.day) and not job["close"] and "CPA" in job["credential"]
    assert job["fit"] == 6 and job["notesPending"]


@pytest.mark.parametrize("heading", [
    "Preferred Qualifications", "Preferred Qualifications, Capabilities, and Skills",
    "Preferred Education", "Preferred Education & Experience", "Preferred Experience",
    "Desirable", "Desired", "Nice to Have", "Nice If You Have", "Bonus",
    "Additional consideration will be given to candidates who possess",
])
def test_flat_and_formatted_optional_sections(heading):
    from jobagent.pipeline.matching import Requirements
    from jobagent.pipeline.review_sections import sections

    for sep, label in (("\n", "**"+heading+"**:"), (" ", heading), (" ", "__"+heading+"__:")):
        body = sep.join(["Minimum Qualifications", "Experience with Python.", label, "MBA required.",
                         "PhD in forestry.", "Responsibilities", "Analyze harvests."])
        req = Requirements.extract(body)
        assert req.required == ["Experience with Python."] and req.duties == "Analyze harvests."
        assert any(s.kind == "preferred" and "MBA" in s.lines[0] for s in sections(body))


@pytest.mark.parametrize("posting,expected", [
    ("A master's degree is required.", "Asks for a master's degree. Your resume lists a bachelor's."),
    ("Master's degree required. Experience may not be substituted.", "Asks for a master's degree. Your resume lists a bachelor's."),
    ("An advanced degree may substitute for experience.", None),
    ("Master's degree may be substituted for two years of experience.", None),
    ("or a master's degree in lieu of experience", None),
    ("An advanced degree can replace up to 2 years of work experience.", None),
    ("A master's degree in botany may substitute for two years' experience.", None),
    ("A master's degree is required and a license replaces experience.", "Asks for a master's degree. Your resume lists a bachelor's."),
    ("Master's Degree, preferred", "Prefers a master's degree. Your resume lists a bachelor's."),
    ("Preferred Education: Master's in agronomy.", "Prefers a master's degree. Your resume lists a bachelor's."),
    ("A master's degree might be useful.", "Check whether a master's degree is required."),
    ("PhD in soil science.", "Asks for a doctorate. Your resume lists a bachelor's."),
    ("Graduate degree (MS/MA/MBA)", "Asks for a master's degree. Your resume lists a bachelor's."),
    ("Minimum qualifications: MS or PhD in botany.", "Asks for a master's degree. Your resume lists a bachelor's."),
    ("Bachelor's degree or master's in agronomy.", None),
    ("For MA positions: specific local rules apply.", None),
    ("CPA would be a plus.", None),
    ("Active CPA license.", "block"),
    ("Graduation date of May 2031.", "block"),
    ("Secret clearance is required.", "block"),
    ("Active TS/SCI clearance", "block"),
    ("Must have a minimum T S/SCI Clearance .", "block"),
    ("Predictive modeling Active Secret Security Clearance You must reside within a commutable distance "
     "of your assigned office with the ability to commute daily, if required.", "block"),
    ("MSC 6201", None),
    ("Send mail to MSC 6201, West Annex.", None),
    ("MSc in agronomy.", "Asks for a master's degree. Your resume lists a bachelor's."),
    ("An MSc degree is preferred.", "Prefers a master's degree. Your resume lists a bachelor's."),
    ("Minimum Clearance Required to Start: Secret", "block"),
    ("TS/SCI clearance with polygraph is required.", "block"),
    ("This position requires an active U.S. Government Security Clearance at the TS/SCI level.", "block"),
    ("Eligible to apply for and maintain a Secret clearance.", "obtain"),
    ("An MS degree in forestry.", "Asks for a master's degree. Your resume lists a bachelor's."),
    ("MA in economics required.", "Asks for a master's degree. Your resume lists a bachelor's."),
    ("Position requires a Master's degree (or foreign equivalent) in oceanography.", "Asks for a master's degree. Your resume lists a bachelor's."),
    ("You must possess a current clearance.", "block"),
    ("Current security clearance.", "block"),
    ("You must hold a clearance.", "block"),
    ("Existing Top Secret clearance.", "block"),
    ("You may need to meet eligibility requirements for access to classified information; Secret clearance is required.", "block"),
    ("Active Secret clearance with ability to obtain Top Secret", "block"),
    ("Ability to obtain a security clearance.", "obtain"),
    ("Must be able to obtain and maintain a Secret clearance.", "obtain"),
    ("Eligible for a security clearance.", "obtain"),
    ("Security clearance obtainable within a reasonable time.", "obtain"),
    ("Secret clearance required, or ability to obtain one.", "obtain"),
    ("Security clearance required, we will sponsor.", "obtain"),
    ("Security clearance required and we will sponsor one.", "obtain"),
    ("Eligible for a clearance; active Secret clearance required.", "block"),
    ("Current Secret clearance and the ability to obtain TS/SCI.", "block"),
    ("Active security clearance preferred; ability to obtain a clearance required.", "obtain"),
    ("Ability to obtain an active clearance.", "obtain"),
    ("Clearance required after hire.", "obtain"),
    ("Active security clearance preferred.", None),
    ("Preferred Qualifications: Current Secret clearance.", None),
    ("Current Public Trust clearance.", None),
    ("This role does not require a clearance.", None),
    ("Clearance is not required.", None),
    ("No active Secret clearance is required.", None),
    ("No current TS/SCI security clearance required.", None),
    ("Clearance Required: None", None),
    ("Our policy states that clearance is required for certain positions.", "conditional"),
    ("Required to hold an active clearance.", "block"),
    ("Security clearance must be held.", "block"),
    ("A clearance is required, but it can be obtained after hire.", "obtain"),
    ("Eligible for a clearance, but a current Secret clearance is required.", "block"),
    ("Current customs clearance is required.", None),
    ("Maintain current clearance of goods.", None),
    ("Citizenship required for positions with a clearance.", None),
    ("A career transition program may grant exceptions for workers with an active clearance.", None),
    ("A security clearance may be needed for one assignment.", "Check whether a clearance is required."),
    ("Security clearance details to follow.", None),
    ("Clearance Required:\nActive Secret", "block"),
    ("Clearance Required: Secret", "block"),
    ("Clearance:\n----\n* TS/SCI", "block"),
    ("Clearance:\n* Active TS/SCI\nDesired Qualifications\nForecasting.", "block"),
    ("Clearance Required:\nApplicants must have at least an active Secret clearance and be able to obtain a clearance at the TS/SCI level.", "block"),
    ("You Have:\n* Experience with sampling\n* Secret clearance\n* Bachelor's degree\nNice If You Have:\n* Forecasting\n"
     "Clearance:\nApplicants selected will be subject to a security investigation and may need to meet eligibility requirements", "block"),
    ("Must have* an active *Top Secret/SCI* U.S Government issued Security Clearance.", "block"),
    ("Must have a valid/ active Top Secret/ SCI Government Security Clearance.", "block"),
    ("Active Department of War (DoW) Top Secret/Sensitive Compartmented Information (TS/SCI) clearance and the ability to maintain it", "block"),
    ("Active TS/SCI with Polygraph level of clearance", "block"),
    ("US Citizens with active *TOP SECRET* clearance", "block"),
    ("Active Secret clearance and able to obtain and hold TS/SCI", "block"),
    ("Secret clearance with ability to maintain", "block"),
    ("Required Certifications None specified. Required Security Clearance Active Top Secret/SCI Required U.S. Citizenship U.S. citizenship is required.", "block"),
    ("Predictive modeling Active Secret Security Clearance You must reside within a commutable distance of the office.", "block"),
    ("Nice to have:\n* Forecasting\nSecurity Clearance:\nActive Secret security clearance required.", "block"),
    ("Clearance Required:\nAbility to Obtain Top Secret SCI (TS/SCI)\nWhat Would Be Nice to Have:\n* An ACTIVE Top Secret clearance", "obtain"),
    ("CLEARANCE REQUIRED FOR START: No\nCLEARANCE TYPE: Secret", "obtain"),
    ("CLEARANCE REQUIRED FOR START: No CLEARANCE TYPE: Secret", "obtain"),
    ("Q-Clearance Required or Eligible", "obtain"),
    ("Must be able to obtain and maintain a US DOD Security Clearance (US Citizenship is required)", "obtain"),
    ("Preferred:\n* An active clearance at any level.\nClearance\nEligibility to obtain a Secret clearance", "obtain"),
    ("You will be required to obtain and maintain an interim and/or final security clearance prior to entrance on duty.", "obtain"),
    ("Active and existing security clearance required after day 1", "obtain"),
    ("Security Clearance:\nThis position does not require a Security Clearance.", None),
    ("Security Clearance Type:\nNone/Not Required\nSecurity Clearance Status:\nNot Required", None),
    ("Clearance Level Must Currently Possess:\nNone\nClearance Level Must Be Able to Obtain:\nNone", None),
    ("requires the candidate to have a minimum of the following clearance(s):\nNone", None),
    ("Security Clearance Requirement:\nNoneThis position is part of our Corporate team.", None),
    ("CLEARANCE REQUIRED FOR START: No CLEARANCE TYPE: None TRAVEL: Yes", None),
    ("Candidates who currently hold an active Secret clearance will receive priority consideration.", None),
    ("Active DHS or DoD clearance (Preferred)", None),
    ("Public Trust Clearance prior to start", None),
    ("When relevant, include:\nCurrent Security Clearance", None),
    ("**Security Clearance:**\n\n---\n- __Secret__", "block"),
    ("Security Clearance\n• TS/SCI clearance with a polygraph", "block"),
    ("Clearance Level: L", "block"),
    ("Clearance: Q", "block"),
    ("Active Secret and able to obtain TS/SCI", "block"),
    ("Nice to have: Forecasting Security Clearance: Active Secret", "block"),
    ("Clearance: Eligible for a Secret clearance.\nRequired\n* Secret clearance", "block"),
    ("Clearance Required: No", None),
    ("Security Clearance: N/A", None),
    ("**Clearance Required:**\n\n----\n- None", None),
    ("Clearance required:\n• N/A", None),
    ("No Secret clearance is required.", None),
    ("Preferred:\n* Forecasting\n__Security Clearance__:\n\n- Eligibility to obtain a Secret clearance", "obtain"),
    ("Clearance Required:\n- Ability to obtain a Secret clearance", "obtain"),
    ("Clearance Required for Start:\nNo\nClearance Type:\nSecret", "obtain"),
    ("Secret clearance required and must be eligible to obtain TS/SCI", "block"),
    ("Active Secret clearance required, you may work remotely.", "block"),
    ("No travel is expected and a current Secret clearance is required.", "block"),
    ("SECURITY CLEARANCE REQUIRED: Active Secret TRAVEL: No", "block"),
    ("Clearance Required: Ability to obtain Secret TRAVEL: No", "obtain"),
    ("We use the query language Q.", None),
    ("Experience with secret management.", None),
    ("Protect trade secret information.", None),
    ("Experience with markdowns and clearance is required.", None),
    ("Review of markdowns and clearance must be completed each week.", None),
    ("Security clearance is a plus.", None),
    ("Review markdowns and clearance.", None),
    ("Handle delegation, clearance, escalation.", None),
    ("Some positions require a clearance.", "conditional"),
    ("This job may require a security clearance.", "conditional"),
])
def test_credentials_and_first_warning(posting, expected):
    from jobagent.pipeline.matching import Requirements
    from jobagent.pipeline.qualifications import credential_gap, selection_block

    profile = triage.CandidateProfile({"school": "Bachelor of Science in Botany."}, (), 3)
    text = "Required\n" + posting
    required = Requirements.extract(text).required
    gap = credential_gap(required, profile.facts.values(), posting=text)
    assert bool(gap) == (expected == "block")
    saved = {"credential_block": dict(reason=gap[0], requirement=gap[1])} if gap else {}
    assert bool(selection_block(text, saved)) == bool(gap)
    _, warnings = notes.rules(text, profile)
    if expected == "conditional":
        expected = "Check whether a clearance is required."
    if expected == "obtain":
        expected = "Needs a security clearance you'd have to obtain."
    if expected == "block":
        expected = gap[0]
    assert [w["note"] for w in warnings] == ([expected] if expected else [])
    assert all(w["line"] in posting for w in warnings)


@pytest.mark.parametrize("line, note", [
    ("Ability to obtain a clearance.", "Needs a security clearance you'd have to obtain."),
    ("Some positions require a clearance.", "Check whether a clearance is required."),
])
def test_clearance_without_resume_keeps_quote_and_skips_comparisons(line, note):
    text = f"Required\n{line}\nMaster's degree required.\n6+ years of experience.\nKnowledge of Tableau."
    main, warnings = notes.rules(text, None)
    assert main == notes.rules(text, triage.CandidateProfile({"a": "Used SQL."}, (), 2))[0]
    assert warnings == [
        {"line": line, "note": note},
        {"line": "Your resume file couldn't be read, so years, tools and degrees weren't compared."},
    ]


def test_degree_warning_precedes_other_checks_even_from_preferred_section():
    text = ("Required\n4+ years of experience.\nExperience with Tableau.\nAbility to obtain a clearance.\n"
            "Preferred Education\nA doctorate in botany.")
    profile = triage.CandidateProfile({"school": "Master of Science in Biology."}, (), 2)
    main, warnings = notes.rules(text, profile)
    assert all("doctorate" not in r["line"] for r in main)
    assert [w["note"] for w in warnings] == [
        "Prefers a doctorate. Your resume lists a master's.",
        "Needs a security clearance you'd have to obtain.",
        "Asks for 4+ years. Your resume lists 2.",
    ]


@pytest.mark.parametrize("education", ["Preferred Education Master's degree.", "A PhD is required."])
def test_degree_does_not_override_native_pass(database, live, education, tmp_path):
    live.add(1, text="Required Qualifications: Experience with SQL. " + education)
    live.answers[1] = probabilities(8, 9)
    assert live.run().scored == 1
    selected = select_daily(database, live.pipe.config, set(), now=live.at(2))
    assert [(p.job_id, p.fit) for p in selected.picks] == [(1, 9)]
    save_delivery(database, selected, live.at(3))
    resume = tmp_path / "fictional-resume.json"
    resume.write_text(json.dumps({"bullets": [{"id": "edu", "text": "Bachelor of Science in Botany."}]}))
    job = today.respond(database, replace(live.pipe.policy, notes="rules"), dict(action="detail", id=1),
                        now=live.at(4), resume_path=resume)
    assert job["gaps"][0] == {"line": "Couldn't confirm this on the company's site."}
    assert job["gaps"][1]["note"].startswith("Prefers" if education.startswith("Preferred") else "Asks for")
    assert job["fit"] == 9 and not job["credential"]


@pytest.mark.parametrize("text,mode", [
    ("Deploy hybrid cloud software.", None), ("Our on-site gym is free.", None),
    ("A hybrid role.", "hybrid"), ("Hybrid schedule.", "hybrid"),
    ("3 days in the office.", "hybrid"), ("This is an on-site position.", "onsite"),
])
def test_work_modes_require_an_arrangement(text, mode):
    posting = SimpleNamespace(location="Austin, TX", raw_text=text)
    decision = SimpleNamespace(location_status="", job=SimpleNamespace(posting=posting))
    assert triage._work_mode(decision) == mode
    posting.location += " (Remote)"
    assert triage._work_mode(decision) == "remote"



@pytest.mark.parametrize("fit_matches,work_matches,status", [(19, 20, 0), (20, 18, 1), (18, 20, 1)])
def test_check_reference_only_reports_aggregate_counts(installed, monkeypatch, capsys, fit_matches, work_matches, status):
    capsys.readouterr()
    path = installed / "fictional-reference.json"
    expected = [0]*6 + [.7, .3, 0, 0]
    items = [{"task": task, "payload": f"Synthetic {i}", "expected": expected}
             for task in ("work", "fit") for i in range(20)]
    path.write_text(json.dumps({"items": items}))

    def rate(task, payload):
        if int(payload.split()[-1]) < (work_matches if task == "work" else fit_matches):
            return expected
        return [0]*6 + [.2, .8, 0, 0]

    monkeypatch.setattr(native, "worker", lambda _: nullcontext(SimpleNamespace(rate=rate)))
    assert main(["--data-dir", str(installed), "scorer", "check", "--reference", str(path)]) == status
    assert capsys.readouterr().out.splitlines() == [
        f"work {work_matches}/20 · largest gap {0 if work_matches == 20 else .5:.6f}",
        f"fit {fit_matches}/20 · largest gap 0.500000" if fit_matches != 20 else "fit 20/20 · largest gap 0.000000",
    ]


@pytest.mark.parametrize("bad", [{}, {"fit": ["x"]*10}, {**LABELS, "work": ["x"]*9},
                                 {**LABELS, "fit": [42]*10}, {**LABELS, "work": [" "]*10}])
def test_private_labels_are_mandatory_and_validated(installed, bad):
    with pytest.raises(native.Unavailable):
        native.validate_labels(json.dumps(bad))
    (installed / "models/nemotron/labels.json").unlink()
    with pytest.raises(native.Unavailable, match="missing"):
        native.load(installed)


def test_gpu_release_timeout_is_logged_not_a_scoring_failure(installed, monkeypatch):
    monkeypatch.setattr(native.time, "sleep", lambda _: None)
    monkeypatch.setattr(native, "free_memory", lambda: 5200)
    with native._logfile(installed) as log:
        native._release(6000, log)
    assert "30 seconds" in (installed / "logs/nemotron.log").read_text()


def test_low_memory_skips_notes_and_reports_job_count(database, live, monkeypatch):
    live.add(1)
    live.add(2)
    monkeypatch.setattr(native, "free_memory", lambda: 1000)
    monkeypatch.setattr(notes, "model_server", lambda *a, **k: pytest.fail("not enough GPU memory"))
    notify = AsyncMock(return_value=1)
    assert asyncio.run(live.pipe.tick(notify, clock=lambda: live.at(2)))
    stages = read_stages(database, live.day)
    assert stages["notes"].counts["left"] == 2
    assert "Notes pending for 2 jobs · low GPU memory." in stages["health"].counts["summary"]
    assert stages["select"].counts["picks"] == 2


def _grader(callback, requests=None):
    def complete(prompt, schema, **kwargs):
        batch = json.loads(prompt.splitlines()[-1])
        if requests is not None:
            requests.append(batch)
        checks = []
        for item in batch["requirements"]:
            ids, covered, missing = callback(item["text"])
            checks.append(dict(requirement=item["number"], ids=ids, covered=covered, missing_part=missing))
        return json.dumps({"checks": checks})
    return SimpleNamespace(complete=complete)


def test_notes_limit_rank_and_batch_meaningful_lines():
    text = """Our mission is to build a brighter tomorrow.
Responsibilities
Prepare financial forecasts in Python with SQL and Tableau.
Develop campaign attribution experiments with SQL.
Build inventory forecasts using PySpark.
Design greenhouse monitoring dashboards.
Audit logs.
Assess supply constraints.
Write regression tests in R.
Conduct inspections of planting sites.
Optimize planning using linear programming.
Support partners.
Required Qualifications
Experience deploying rain sensors. Knowledge of irrigation systems.
Strong written communication skills.
Base salary is $100,000.
Office zones include the northern coast.
Applications are limited to three per month.
We use AI tools during the hiring process.
Equal opportunity for all applicants.
Submit your resume online.
Paid time off and health insurance."""
    lines = notes.requirements(text)
    assert len(lines) == 10 and sum(r for _, r in lines) == 2 and all(r for _, r in lines[:2])
    assert not any(s in str(lines) for s in ("mission", "time off", "zones", "AI tools", "salary",
                                               "Applications", "resume", "opportunity", "Support partners"))
    profile = triage.CandidateProfile({"a": "Painted chairs.", "z": "Used SQL, Tableau and Python."}, (), 1)
    batch = []
    checks = notes.assess(_grader(lambda _: (["a"], "all", None), batch), lines, profile)
    assert [len(b["requirements"]) for b in batch] == [6, 4]
    assert batch[0]["resume"][0]["id"] == "z"
    assert [c["ids"] for c in checks if c["support"] == "meets"] == [["z"], ["z"]]
    assert any(c["support"] == "unverified" for c in checks)


def test_grounding_ignores_generic_overlap_uses_retrieved_passage_and_caps_reuse():
    from jobagent.pipeline.note_evidence import passage
    fact = "Leaf Works · Data Analyst · Jan 2020 – May 2021. Cleaned purchase histories. Used PostgreSQL for irrigation."
    origin = "Employment · Leaf Works · Data Analyst"
    profile = triage.CandidateProfile({"a": "Business data analysis and team experience.", "b": fact}, (), 1, {"b": origin})
    lines = [("Data analyst experience at Leaf Works in May 2021.", True),
             ("Build SQL irrigation dashboards.", False), ("Review SQL.", False),
             ("Use SQL for purchase histories.", False), ("Prepare retail reports.", False)]
    checks = notes.assess(_grader(lambda _: (["a"], "all", None)), lines, profile)
    assert [(c["ids"], c["requirement"]) for c in checks if c["support"] == "meets"] == [
        (["b"], lines[1][0]), (["b"], lines[3][0])]
    assert passage(fact, origin, lines[1][0]) == "Used PostgreSQL for irrigation."
    assert sum(c["support"] == "unverified" for c in checks) == 3


def test_five_most_specific_matches_even_with_uncited_retrieval():
    facts = {k: f"Used {k}." for k in ("SQL", "Python", "Tableau", "Power BI", "Snowflake", "Airflow")}
    profile = triage.CandidateProfile(facts, (), 1)
    lines = [(f"Use {k}.", False) for k in facts] + [("Use Python and SQL for seasonal forecasts.", False)]
    checks = notes.assess(_grader(lambda _: ([], "most", None)), lines, profile)
    assert len(checks) == 5 and checks[0]["requirement"] == lines[-1][0]
    assert all(c["ids"] and c["support"] == "meets" for c in checks)


@pytest.mark.parametrize("covered", ["all", "none"])
def test_quiet_tools_cannot_create_model_matches_or_hide_other_checks(covered):
    profile = triage.CandidateProfile({"k": "Used SQL for crop forecasts."}, (), 2)
    lines = [(line, True) for line in (
        "Use SQL and Tableau.", "Tableau or Power BI.", "Excel and Power BI.",
        "Build and maintain data pipelines with Excel.", "A CPA license and Tableau would be helpful.",
    )]
    model = _grader(lambda _: (["k"], covered, "Tableau"))
    checks = notes.assess(model, lines, profile, quiet_tools={"excel", "tableau"})
    assert [c["gap"] for c in checks] == ["tool", "ownership", "credential"]
    assert checks[0]["note"] == "Power BI isn't on your resume."


def test_model_notes_refresh_only_when_quiet_groups_change(database, live, monkeypatch):
    live.add(1, text="Required\nExperience with Tableau.")
    assert live.run().scored == 1
    with connect_db(database) as db:
        db.execute("INSERT INTO picks VALUES(1,?,'da',1,NULL,6,?)", (str(live.day), live.at(1).isoformat()))
    calls = []
    model = _grader(lambda _: ([], "none", "Tableau"), calls)
    monkeypatch.setattr(notes, "model_server", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(notes.LocalModel, "connect", lambda *a: model)

    def prepare(day, quiet):
        config = live.pipe.config
        settings = json.loads(config.read_text())
        settings["selection"]["quiet_tools"] = quiet
        config.write_text(json.dumps(settings))
        offset = timedelta(days=day)
        notes.prepare(database, config, live.pipe.profile, lambda: live.at(3)+offset, live.at(6, 45)+offset)
        with connect_db(database) as db:
            return json.loads(db.execute("SELECT assessment FROM job_scores").fetchone()[0])["checks"]

    assert prepare(0, [])[0]["gap"] == "tool"
    assert prepare(1, ["tAbLeAu", "spreadsheet"]) == []
    assert prepare(2, ["Excel", "Tableau"]) == []
    assert len(calls) == 2 and calls[0] == calls[1]
    assert prepare(3, [])[0]["gap"] == "tool"


def test_warning_order_named_tools_and_ownership_before_model_opinions():
    profile = triage.CandidateProfile({"k": "Used Python to automate orders."}, (), 2)
    model = _grader(lambda _: (["k"], "some", "causal inference"))
    lines = [("Causal inference.", True), ("Build and maintain data pipelines.", False),
             ("Tableau experience.", True), ("4+ years of experience.", True), ("Active CPA license.", True)]
    checks = notes.assess(model, lines, profile)
    assert [c["gap"] for c in checks] == ["credential", "tenure", "tool"]
    assert checks[-1]["note"] == "Tableau isn't on your resume."
    checks = notes.assess(model, lines[:2] + [("Estimate snowfall.", False)], profile)
    assert [c["gap"] for c in checks] == ["ownership", "other"]
    assert checks[-1]["note"] == "Not clear from your resume: causal inference."
    unknown = notes.assess(model, [("Identify rare storms.", True)], profile)
    assert "causal" not in str(unknown)


@pytest.mark.parametrize("line", ["Tableau or Python", "Tableau or similar", "Tools such as Power BI and Tableau",
                                  "Python, R, or SQL", "Tableau or an equivalent tool"])
def test_alternative_tools_do_not_create_factual_gaps(line):
    profile = triage.CandidateProfile({"a": "Used Python for scheduling."}, (), 3)
    result = notes.assess(_grader(lambda _: (["a"], "all", None)), [(line, True)], profile)
    assert not any(c.get("gap") for c in result)



@pytest.mark.parametrize("text", [
    "A current CPA license would be helpful.",
])
def test_ambiguous_credentials_are_questions_not_blocks(text):
    from jobagent.pipeline.qualifications import credential_gap
    profile = triage.CandidateProfile({"k": "Designed irrigation pumps."}, (), 2)
    assert not credential_gap([text], profile.facts.values())
    check, = notes.assess(_grader(lambda _: (["k"], "all", None)), [(text, True)], profile)
    assert check["gap"] == "credential" and check["note"] == "Check whether this is required."


@pytest.mark.parametrize("line", [
    "No more than three applications per candidate.", "You may apply to just two jobs every thirty days.",
    "Our office zones are based on commutes.", "The base pay range is set by region.",
    "Use of AI in the hiring process is disclosed to applicants.", "Submit your resume and contact information.",
    "We are an equal employment opportunity employer.", "Our mission is to bring reading to every school.",
    "Paid time off starts after three months.", "Located in Austin, TX.", "Remote position with some travel.",
    "The company is a leading provider of reading materials.", "We offer employee stock options.",
])
def test_notes_drop_unrelated_prose_even_in_required_sections(line):
    required = "Candidates must have experience designing forecasts."
    assert notes.requirements(f"Required Qualifications: {line} {required}") == [(required, True)]


def test_notes_failure_is_counted_and_sanitized(database, live, monkeypatch):
    live.add(1)
    live.add(2)
    monkeypatch.setattr(notes, "model_server", lambda *a, **kw: nullcontext())
    def fail(*a, **kw):
        raise LocalModelError("PRIVATE JOB TEXT")
    monkeypatch.setattr(notes.LocalModel, "connect", fail)
    assert asyncio.run(live.pipe.tick(AsyncMock(), clock=lambda: live.at(2)))
    stages = read_stages(database, live.day)
    assert stages["notes"].counts["left"] == 2
    assert "Notes pending for 2 jobs · Qwen unavailable." in stages["health"].counts["summary"]
    assert "PRIVATE" not in str(stages)


def test_ownership_is_only_a_note_even_for_confident_model():
    line = "Experience deploying and monitoring models in production."
    profile = triage.CandidateProfile({"a": "Estimated sales with linear regression."}, (), 3)
    check, = notes.assess(_grader(lambda _: (["a"], "all", None)), [(line, True)], profile)
    assert check["note"] == "Asks for models running in production. Your resume doesn't show one."


@pytest.mark.parametrize(("posting", "expected"), [
    ("Does this position require a security clearance?", "omit"),
    ("Can you build a forecast in Python?", "omit"),
    ("No unsolicited resumes will be accepted.", "omit"),
    ("Recruiting partners will not receive referral fees.", "omit"),
    ("We welcome requests for accommodation.", "omit"),
    ("Contact our accessibility team for assistance.", "omit"),
    ("Disability and inclusion are important to our company.", "omit"),
    ("An equal employment opportunity employer.", "omit"),
    ("https://orchard.example/benefits to learn more", "omit"),
    ("//jobs.orchard.example/benefits) to learn more", "omit"),
    ("Fluency in English is essential.", "omit"),
    ("English language proficiency required.", "omit"),
    ("The requirements listed are representative of our typical candidate.", "omit"),
    ("It's something everyone here embraces.", "omit"),
    ("We're looking for an exceptional analyst to help shape our future.", "omit"),
    ("5. Experience building SQL queries.", "Experience building SQL queries."),
    ("12) Present demand estimates to growers.", "Present demand estimates to growers."),
    ("Bonuses (Not at All Necessary):\nA PhD in hydrology.", "omit"),
    ("What other skills/experience would be helpful to have?\nMaster's in biology.", "omit"),
    ("It'd be even better if you have one or more of the following: A current CPA license.", "omit"),
    ("Ideal Candidates\nAn MBA in management.", "omit"),
    ("Ideal candidate will have a PhD in botany.", "omit"),
    ("For MA positions: It is unlawful to require a lie detector test.", "omit"),
    ("For MS positions: Contact the local office.", "omit"),
    ("MS required, PhD preferred", "allow"),
    ("Travel to MA required.", "allow"),
    ("MS required", "allow"),
    ("Work in Amherst, MA is required.", "allow"),
    ("MS Office and SQL skills are required.", "allow"),
    ("Forecasting experience is preferred. (If M.S. degree, a minimum of 2+ years required)", "allow"),
    ("Time spent obtaining an advanced degree counts towards this.", "allow"),
    ("Bachelor's degree or equivalent experience is necessary. A master's degree if no experience.", "allow"),
    ("Bachelor's in Botany, plus 4+ years\nMaster's in one of the fields above, plus 2+ years", "allow"),
    ("PhD in economics. Equivalent substantial research experience will also be considered.", "allow"),
    ("Master's in chemistry. We will also consider exceptional individuals with industry experience.", "allow"),
    ("Bachelor's degree in agriculture or equivalent practical experience\nMaster's in soil science\nCertifications in irrigation", "allow"),
    ("Position requires a Master's degree (or foreign equivalent) in finance or a bachelor's and 3 years.", "allow"),
    ("You don't need a CPA.", "allow"),
    ("CPA certification may be requested.", "question"),
])
def test_posting_lines_and_credential_decisions(posting, expected):
    from jobagent.pipeline.matching import Requirements
    from jobagent.pipeline.qualifications import credential_gap

    text = "Required\n" + posting
    profile = triage.CandidateProfile({"a": "BS in Botany."}, (), 5)
    required = Requirements.extract(text).required
    block = credential_gap(required, profile.facts.values(), posting=text)
    lines = notes.requirements(text)
    main, warnings = notes.rules(text, profile)
    assert not block
    assert all(item["line"] in text and set(item) == {"line"} for item in main)
    if expected == "omit":
        assert not lines and not main
        if warnings:
            assert warnings[0]["note"].startswith("Prefers ")
    elif expected == "question":
        assert warnings == [{"line": posting, "note": "Check whether this is required."}]
    elif expected == "allow":
        assert not any("undocumented" in item["note"] for item in warnings)
    else:
        assert lines == [(expected, True)] and main == [{"line": expected}]


def test_rules_night_never_starts_qwen_or_reports_pending_notes(database, live, monkeypatch):
    cfg = json.loads(live.pipe.config.read_text())
    del cfg["selection"]["notes"]
    live.pipe.config.write_text(json.dumps(cfg))
    pipe = Pipeline(database, live.pipe.config, live.pipe.boards, live.pipe.profile)
    assert pipe.policy.notes == "rules"
    live.add(1, text="Required\nExperience with SQL.\n4+ years of experience.\nKnowledge of Tableau.")
    monkeypatch.setattr(notes, "prepare", lambda *a: pytest.fail("rules mode should skip preparation"))
    notify = AsyncMock(return_value=1)
    assert asyncio.run(pipe.tick(notify, clock=lambda: live.at(2)))
    assert live.events == ["start native", "stop native"]
    stages = read_stages(database, live.day)
    assert "notes" not in stages and "notes" not in stages["health"].counts["summary"].lower()
    # A restart after switching from model mode must ignore stale pending counts.
    notes._record(database, str(live.day), 1, "Qwen unavailable")
    assert asyncio.run(pipe.tick(notify, clock=lambda: live.at(7)))
    assert "notes" not in read_stages(database, live.day)["health"].counts["summary"].lower()
    detail = today.respond(database, pipe.policy, {"action":"detail", "id":1}, now=live.at(7),
                           resume_path=pipe.profile)
    assert detail["rules"] and not detail["notesPending"] and not detail["unfinished"]
    assert any(item["line"] == "Experience with SQL." for item in detail["why"])
    assert all(set(item) == {"line"} for item in detail["why"])


def test_flat_posting_uses_own_sentences_and_only_proven_warnings():
    profile = triage.CandidateProfile({"a": "Used Python to track crop sales."}, (), 2)
    intro = "We're looking for an exceptional forecaster to help shape our plans. "
    duties = ["You will forecast demand.", "This role involves measuring harvest yields.",
              "Present the weekly figures to growers.", "Build and maintain ETL pipelines."]
    body = intro + " ".join(duties) + " Our mission is growing food for everyone."
    main, checks = notes.rules(body, profile)
    assert {item["line"] for item in main} == set(duties)
    assert len(checks) == 1 and checks[0]["line"] == duties[-1]
    needs = ["Knowledge of Tableau.", "Proficiency in Python.", "Experience in seasonal forecasting.",
             "4+ years of experience.", "Active CPA license.", "Ability to measure uncertainty.",
             "Experience with plant biology."]
    main, checks = notes.rules(body + " " + " ".join(needs), profile)
    assert len(main) == 6 and all(item["line"] in needs for item in main)
    assert [check["line"] for check in checks] == [needs[4], needs[3], needs[0]]
    assert all("Not clear" not in item["note"] for item in checks)


@pytest.mark.parametrize("key,value", [("quiet_tools", "Tableau"), ("quiet_tools", [None]),
                                       ("quiet_tools", [" "]), ("quiet_tools", ["unknown SQL tool"]),
                                       ("quiet_tools", ["statistics"]),
                                       ("notes","auto"), ("notes",None), ("include_freelance_gigs",1),
                                       ("include_freelance_gigs","false")])
def test_invalid_new_selection_settings(live, key, value):
    from jobagent.pipeline.filters import load_filter_policy
    config = live.pipe.config
    cfg = json.loads(config.read_text())
    cfg["selection"][key] = value
    config.write_text(json.dumps(cfg))
    with pytest.raises(ValueError, match=key):
        load_filter_policy(config)
