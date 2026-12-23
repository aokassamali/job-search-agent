import asyncio
from dataclasses import replace
from datetime import UTC, datetime
import fcntl
import json
import os
from pathlib import Path
import runpy
import shutil
import socket
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock
import xml.etree.ElementTree as ET

import httpx
import pytest

from jobagent.cli import main
from jobagent.db import connect_db, save_jobs
from jobagent.discord_bot import DiscordSettings
from jobagent.pipeline import audit
from jobagent.pipeline.fetch import FetchResult
from jobagent.pipeline.normalize import Job
from jobagent.pipeline.triage import TriageSettings
from jobagent.providers.local import LocalModel, LocalModelError
from jobagent.providers.server import _server_env, model_server
from jobagent.scheduler import Pipeline
from jobagent.service import _run


@pytest.fixture
def fixture_llama(tmp_path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    model = tmp_path / "owner's test model.gguf"
    model.touch()
    executable = tmp_path / "fixture server"
    executable.write_text(f"#!{sys.executable}\n" + """from http.server import BaseHTTPRequestHandler, HTTPServer
import json, os, pathlib, sys
class Model(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"data":[{"id":"fixture"}]}')
    def do_POST(self):
        assert self.path == "/v1/chat/completions"
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        work = {"track":"other", "work_mode":None, "reason":"Fixture work assessment.", "work_alignment":2}
        message = {"content":json.dumps(work)}
        if args[args.index("--reasoning") + 1] == "on":
            assert args[args.index("--reasoning-budget") + 1] == "256"
            assert payload["chat_template_kwargs"]["enable_thinking"] and payload["reasoning_effort"] == "low"
            message["reasoning_content"] = "private scratch text"
        else:
            assert payload["reasoning_effort"] == "none"
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({"choices":[{"message":message}]}).encode())
args = sys.argv
print("Fixture model started", flush=True)
pathlib.Path(args[args.index('-m') + 1]).write_text(str(os.getpid()))
HTTPServer((args[args.index('--host') + 1], int(args[args.index('--port') + 1])), Model).serve_forever()
""")
    executable.chmod(0o700)
    return model, executable, TriageSettings(f"http://127.0.0.1:{port}/v1", None, 2, 5)


def test_managed_server_starts_on_demand_reuses_existing_listener_and_closes_on_failure(fixture_llama, monkeypatch):
    model, executable, settings = fixture_llama
    monkeypatch.setenv("JOBAGENT_MODEL_PATH", str(model))
    monkeypatch.setenv("JOBAGENT_LLAMA_SERVER", str(executable))
    with pytest.raises(ValueError, match="fixture scoring error"), model_server(settings):
        pid = int(model.read_text())
        with model_server(settings):
            assert int(model.read_text()) == pid
        with pytest.raises(LocalModelError, match="left running"), model_server(settings, benchmark=False):
            pytest.fail("comparison must not borrow an existing process")
        os.kill(pid, 0)
        raise ValueError("fixture scoring error")
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    monkeypatch.setenv("JOBAGENT_LLAMA_SERVER", "/bin/false")
    with pytest.raises(LocalModelError, match="exited during startup"), model_server(settings):
        pytest.fail("child never became ready")


@pytest.fixture
def install_model_paths(tmp_path, sample_data, monkeypatch):
    repo = tmp_path / "installed clone"
    repo.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("JOBAGENT_MODEL_PATH", raising=False)
    monkeypatch.delenv("JOBAGENT_LLAMA_SERVER", raising=False)
    start = tmp_path / ".local/share/jobagent/start"
    start.parent.mkdir(parents=True)
    installer = runpy.run_path(str(sample_data.parent / "ops/install-wsl.py"))

    def install(model, binary):
        start.write_text(installer["launcher"](repo, "/unused/uv", model, str(binary)))
        return repo

    return install


def cuda_fixture(tmp_path):
    folder = tmp_path / "llama-b123"
    folder.mkdir()
    (folder / "libggml-cuda.so").touch()
    binary = folder / "llama-server"
    binary.write_text("#!/bin/sh\necho 'Available devices:'\necho '  (none)'\n")
    binary.chmod(0o700)
    runtime = tmp_path / "cudart-llama-b123-bin-ubuntu-cuda-12.8-x64"
    runtime.mkdir()
    for name in ("cudart", "cublas", "cublasLt"):
        (runtime / f"lib{name}.so.12").touch()
    return binary, runtime


def test_device_check_and_live_child_find_same_bundle_without_changing_parent(
    tmp_path, fixture_llama, install_model_paths, monkeypatch, capfd,
):
    model, fixture, settings = fixture_llama
    binary, runtime = cuda_fixture(tmp_path)
    binary.write_text(f'''#!{sys.executable}
import os, sys
assert os.environ["LD_LIBRARY_PATH"] == {str(runtime) + ":/existing"!r}
if "--list-devices" in sys.argv:
    print("Available devices:\\n  CUDA0: Test GPU", file=sys.stderr)
else:
    assert sys.argv[sys.argv.index("-ngl") + 1] == "99"
    os.execv({str(fixture)!r}, sys.argv)
''')
    monkeypatch.delenv("JOBAGENT_CUDA_RUNTIME_DIR", raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/existing")
    repo = install_model_paths(model, binary)
    monkeypatch.chdir(repo)
    assert main(["model-status"]) == 0
    assert "CUDA0: Test GPU" in capfd.readouterr().out
    assert model.read_text() == "" and not (repo / "data").exists()
    monkeypatch.setenv("JOBAGENT_LLAMA_SERVER", str(binary))
    monkeypatch.setenv("JOBAGENT_MODEL_PATH", str(model))
    with model_server(settings):
        assert int(model.read_text()) > 0
        assert os.environ["LD_LIBRARY_PATH"] == "/existing"


def test_device_check_cpu_and_runtime_override(tmp_path, monkeypatch, capsys):
    binary, runtime = cuda_fixture(tmp_path)
    monkeypatch.setenv("JOBAGENT_LLAMA_SERVER", str(binary))
    monkeypatch.delenv("LD_LIBRARY_PATH", raising=False)
    monkeypatch.setenv("JOBAGENT_CUDA_RUNTIME_DIR", "off")
    assert "LD_LIBRARY_PATH" not in _server_env(str(binary))
    assert main(["model-status"]) == 1
    assert "No accelerator" in capsys.readouterr().out
    monkeypatch.setenv("JOBAGENT_CUDA_RUNTIME_DIR", "relative")
    with pytest.raises(ValueError, match="absolute"):
        _server_env(str(binary))
    monkeypatch.setenv("JOBAGENT_CUDA_RUNTIME_DIR", str(runtime))
    assert _server_env(str(binary))["LD_LIBRARY_PATH"] == str(runtime)


@pytest.mark.parametrize("problem", ["wrong-build", "incomplete", "ambiguous", "shared"])
def test_never_guess_runtime_for_incompatible_or_unsafe_bundles(tmp_path, monkeypatch, problem):
    binary, runtime = cuda_fixture(tmp_path)
    monkeypatch.delenv("JOBAGENT_CUDA_RUNTIME_DIR", raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/existing")
    if problem == "wrong-build":
        runtime.rename(tmp_path / runtime.name.replace("b123", "b999"))
    if problem == "incomplete":
        (runtime / "libcublasLt.so.12").unlink()
    if problem == "ambiguous":
        shutil.copytree(runtime, tmp_path / runtime.name.replace("12.8", "12.6"))
    if problem == "shared":
        runtime.chmod(0o777)
    assert _server_env(str(binary))["LD_LIBRARY_PATH"] == "/existing"


def test_manual_audit_replays_with_installed_wsl_paths_and_releases_model(
    database, postings, sample_data, fixture_llama, install_model_paths, monkeypatch, capfd,
):
    model, binary, settings = fixture_llama
    repo = install_model_paths(model, binary)
    config = repo / "config.yaml"
    config_data = json.loads((sample_data.parent / "config.yaml").read_text())
    config_data["providers"]["triage"]["base_url"] = settings.base_url
    config.write_text(json.dumps(config_data))
    save_jobs(database, [replace(Job(**postings[0]), posted_at="2026-12-10")])
    with connect_db(database) as conn:
        conn.execute("INSERT INTO picks(job_id,pick_date,track,rank) VALUES (1,'2026-12-11','da',1)")
    args = ["--data-dir", str(database.parent), "audit-picks", "--date", "2026-12-11",
            "--config", str(config), "--profile", str(sample_data / "master_resume.yaml")]
    assert main(args) == 0
    assert "replay" not in json.loads(capfd.readouterr().out)[0]
    assert model.read_text() == ""
    lock = database.with_suffix(".triage_database.lock")
    assert not lock.exists()
    score_job = audit._score_job

    def score_with_nightly_lock(*args):
        with lock.open("r") as handle, pytest.raises(BlockingIOError):
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return score_job(*args)

    monkeypatch.setattr(audit, "_score_job", score_with_nightly_lock)
    result = main([*args, "--replay"])
    captured = capfd.readouterr()
    assert result == 0, captured.err
    assert "Fixture model started" in captured.err
    item, = json.loads(captured.out)
    assert item["replay"]["work_alignment"] == 2 and item["model_calls"] == 1
    with pytest.raises(ProcessLookupError):
        os.kill(int(model.read_text()), 0)
    with lock.open("r") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.parametrize("unsupported", [False, True])
def test_compare_reasoning_one_slot_two_modes_no_writes_or_link_checks(
    database, postings, sample_data, fixture_llama, install_model_paths, monkeypatch, capfd, unsupported,
):
    model, binary, settings = fixture_llama
    repo = install_model_paths(model, binary)
    config = repo / "config.yaml"
    data = json.loads((sample_data.parent / "config.yaml").read_text())
    data["providers"]["triage"]["base_url"] = settings.base_url
    config.write_text(json.dumps(data))
    save_jobs(database, [replace(Job(**postings[0]), posted_at="2026-12-10")])
    with connect_db(database) as conn:
        conn.execute("INSERT INTO picks(job_id,pick_date,track,rank) VALUES (1,'2026-12-11','da',1)")
    original = database.read_bytes()
    monkeypatch.setattr(audit.availability, "probe", lambda *args: pytest.fail("unexpected public request"))
    modes = []

    def managed(settings, **kwargs):
        assert settings.parallel_slots == 1
        modes.append(kwargs["benchmark"])
        if kwargs["benchmark"]:
            with pytest.raises(ProcessLookupError):
                os.kill(int(model.read_text()), 0)
            if unsupported:
                raise LocalModelError("unsupported server")
        return model_server(settings, **kwargs)

    monkeypatch.setattr(audit, "model_server", managed)
    args = ["--data-dir", str(database.parent), "audit-picks", "--date", "2026-12-11",
            "--config", str(config), "--profile", str(sample_data / "master_resume.yaml"),
            "--compare-reasoning", "--summary", "--job-id", "1"]
    result = main(args)
    captured = capfd.readouterr()
    assert result == int(unsupported), captured.err
    assert "private scratch" not in captured.out and "reason" not in json.loads(captured.out)[0]["saved"]
    comparison = json.loads(captured.out)[0]["comparison"]
    assert modes == [False, True]
    assert not comparison["off"]["reasoning_observed"] and comparison["off"]["work_alignment"] == 2
    if unsupported:
        assert comparison["on"]["failed_stage"] == "server_start"
    else:
        assert comparison["on"]["reasoning_observed"] and comparison["on"]["work_alignment"] == 2
    with pytest.raises(ProcessLookupError):
        os.kill(int(model.read_text()), 0)
    assert database.read_bytes() == original and not (database.parent / "traces").exists()


@pytest.mark.parametrize("override", ["JOBAGENT_MODEL_PATH", "JOBAGENT_LLAMA_SERVER"])
def test_replay_configuration_overrides_each_installed_path(fixture_llama, install_model_paths, monkeypatch, override):
    model, binary, settings = fixture_llama
    if override == "JOBAGENT_MODEL_PATH":
        repo = install_model_paths(model.with_name("old.gguf"), binary)
        monkeypatch.setenv(override, str(model))
    else:
        repo = install_model_paths(model, binary.with_name("old-server"))
        monkeypatch.setenv(override, str(binary))
    with model_server(settings, project_dir=repo):
        os.kill(int(model.read_text()), 0)


@pytest.mark.parametrize("other_install", [False, True])
def test_unconfigured_replay_names_missing_setting_and_ignores_other_clones(
    fixture_llama, install_model_paths, other_install, tmp_path,
):
    model, binary, settings = fixture_llama
    if other_install:
        install_model_paths(model, binary)
    with pytest.raises(LocalModelError, match="JOBAGENT_MODEL_PATH.*--replay"):
        with model_server(settings, project_dir=tmp_path / "another clone"), httpx.Client(trust_env=False) as client:
            LocalModel.connect(client, settings.base_url, None)
    assert model.read_text() == ""


def test_run_and_serve_cli_use_owner_paths_and_mode(tmp_path, sample_data, monkeypatch):
    seen = []
    monkeypatch.setattr("jobagent.cli.run_service", lambda pipeline, once: seen.append((pipeline, once)) or True)
    for command in ("run", "serve"):
        assert main(["--data-dir", str(tmp_path), command, "--boards", str(sample_data / "public_boards.yaml"),
                     "--config", str(sample_data.parent / "config.yaml"), "--profile", str(sample_data / "master_resume.yaml")]) == 0
    assert [once for _, once in seen] == [True, False]
    assert all(p.db == tmp_path / "agent.db" and p.profile == sample_data / "master_resume.yaml" for p, _ in seen)


def test_service_runs_due_work_while_gateway_is_offline_and_registers_one_scheduler(monkeypatch):
    async def check():
        worked = asyncio.Event()
        gateway = asyncio.Event()

        class OfflineBot:
            def __init__(self, *args):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def login(self, token):
                gateway.set()
                raise OSError("fixture offline")

        async def tick(deliver, report):
            assert report is None
            worked.set()
            return True

        monkeypatch.setattr("jobagent.service.JobAgentBot", OfflineBot)
        pipeline = SimpleNamespace(db=None, schedule=SimpleNamespace(zone=UTC), tick=tick)
        service = asyncio.create_task(_run(pipeline, DiscordSettings("fixture", 1, 2), False))
        try:
            await asyncio.wait_for(asyncio.gather(gateway.wait(), worked.wait()), timeout=3)
        finally:
            service.cancel()
            with pytest.raises(asyncio.CancelledError):
                await service

    asyncio.run(check())


def test_one_shot_does_not_log_in_when_no_discord_action_is_due(database, monkeypatch):
    login = AsyncMock(side_effect=AssertionError("unexpected Discord login"))
    monkeypatch.setattr("jobagent.discord_bot.JobAgentBot.login", login)
    pipeline = SimpleNamespace(db=database, tick=AsyncMock(return_value=True))
    assert asyncio.run(_run(pipeline, DiscordSettings("fixture", 1, 2), True))
    login.assert_not_awaited()


def test_cli_catchup_sends_one_empty_day_through_discord_client_and_skips_repeat_login(database, sample_data, monkeypatch):
    now = datetime(2026, 12, 10, 18, tzinfo=UTC)
    original = Pipeline.tick
    monkeypatch.setattr(Pipeline, "tick", lambda self, deliver, report: original(self, deliver, report, clock=lambda: now))
    monkeypatch.setattr("jobagent.scheduler.fetch_sources", lambda db, boards: [FetchResult(b) for b in boards])
    monkeypatch.setattr("jobagent.scheduler.fetch_one_page", lambda *args: {"status": "ok", "batches": []})
    for key, value in {"DISCORD_BOT_TOKEN": "fixture", "DISCORD_OWNER_ID": "101",
                       "DISCORD_DAILY_CHANNEL_ID": "102", "DISCORD_BOARD_CHANNEL_ID": ""}.items():
        monkeypatch.setenv(key, value)
    author = {"id": "103", "username": "Fixture", "discriminator": "0", "avatar": None, "bot": True}
    login = AsyncMock(return_value=author)
    monkeypatch.setattr("discord.http.HTTPClient.static_login", login)
    monkeypatch.setattr("discord.Client.application_info", AsyncMock(return_value=SimpleNamespace(
        id=103, flags=0, interactions_endpoint_url=None)))
    monkeypatch.setattr("discord.http.HTTPClient.get_channel", AsyncMock(return_value={
        "id": "102", "type": 0, "name": "daily", "guild_id": "104", "position": 0, "permission_overwrites": [],
    }))
    monkeypatch.setattr("discord.http.HTTPClient.logs_from", AsyncMock(return_value=[]))
    contents = []

    async def send(http, channel_id, *, params):
        assert "embeds" not in params.payload and params.payload["allowed_mentions"] == {"parse": []}
        contents.append(params.payload["content"])
        return {"id": "1000", "type": 0, "content": contents[-1], "author": author, "embeds": []}

    monkeypatch.setattr("discord.http.HTTPClient.send_message", send)
    command = ["--data-dir", str(database.parent), "run", "--config", str(sample_data.parent / "config.yaml")]
    assert main(command) == main(command) == 0
    assert contents == ["No matches today."]
    from jobagent.scheduler import discovery_summary, read_stages, scoring_summary
    stages = read_stages(database, now.date())
    assert "scheduled feeds" in discovery_summary(stages) and "0 scores saved" in scoring_summary(stages)
    assert stages["notify"].counts["message"] == "1000"
    login.assert_awaited_once()


def test_wsl_launcher_preserves_paths_and_windows_logon_task_keeps_a_foreground_client(tmp_path):
    installer = runpy.run_path(str(Path(__file__).resolve().parents[1] / "ops/install-wsl.py"))
    repo = tmp_path / "owner's clone"
    repo.mkdir()
    uv = tmp_path / "fake uv"
    uv.write_text("#!/bin/sh\npwd\nprintenv JOBAGENT_MODEL_PATH JOBAGENT_LLAMA_SERVER\nprintf '%s\\n' \"$@\"\n")
    uv.chmod(0o700)
    model = tmp_path / "my model.gguf"
    server = "/path with space/llama-server"
    result = subprocess.run(["/bin/sh"], input=installer["launcher"](repo, str(uv), model, server),
                            text=True, check=True, capture_output=True)
    assert result.stdout.splitlines() == [str(repo), str(model), server, "run", "--no-sync", "--env-file", ".env", "jobagent", "serve"]
    task = ET.fromstring(installer["windows_task"]("S-1-5-21-1", "Ubuntu Dev", "owner", r"C:\Windows\System32\wsl.exe",
                                                   r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"))
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    assert task.findtext(".//t:ExecutionTimeLimit", namespaces=ns) == "PT0S"
    assert task.findtext(".//t:LogonTrigger/t:UserId", namespaces=ns) == "S-1-5-21-1"
    args = task.findtext(".//t:Exec/t:Arguments", namespaces=ns)
    assert "-WindowStyle Hidden" in args
    assert "'--distribution' 'Ubuntu Dev' '--user' 'owner' '--exec' '/bin/sh' '-c'" in args
    assert "systemctl --user start jobagent.service && exec /bin/sleep infinity" in args


@pytest.fixture
def wsl_executables(tmp_path, monkeypatch):
    def executable(relative, script="exit 0"):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"#!/bin/sh\n{script}\n")
        path.chmod(0o755)
        return path

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path / "path"))
    monkeypatch.delenv("JOBAGENT_MODEL_PATH", raising=False)
    monkeypatch.delenv("JOBAGENT_LLAMA_SERVER", raising=False)
    return executable


def test_installer_prefers_an_override_then_exported_path_over_other_builds(wsl_executables, monkeypatch):
    find = runpy.run_path(str(Path(__file__).resolve().parents[1] / "ops/install-wsl.py"))["find_llama_server"]
    from_flag = wsl_executables("custom server")
    from_env = wsl_executables("configured/llama-server")
    from_path = wsl_executables("path/llama-server")
    wsl_executables("llama.cpp/build/bin/llama-server")
    assert find(None) == str(from_path)
    monkeypatch.setenv("JOBAGENT_LLAMA_SERVER", str(from_env))
    assert find(None) == str(from_env)
    assert find(str(from_flag)) == str(from_flag)
    with pytest.raises(ValueError, match="--llama-server"):
        find("/missing/explicit/server")


def test_discovery_preserves_link_ignores_nonexecutables_and_identifies_distinct_builds(wsl_executables, tmp_path):
    find = runpy.run_path(str(Path(__file__).resolve().parents[1] / "ops/install-wsl.py"))["find_llama_server"]
    cpu = wsl_executables("llama.cpp/build/bin/llama-server")
    cpu.chmod(0o644)
    with pytest.raises(ValueError, match="exported PATH"):
        find(None)
    gpu = wsl_executables("llama.cpp/build-cuda/bin/llama-server")
    alias = tmp_path / "llama.cpp/llama-server"
    alias.symlink_to(gpu)
    assert find(None) == str(alias)
    cpu.chmod(0o755)
    with pytest.raises(ValueError, match="multiple") as error:
        find(None)
    assert str(alias) in str(error.value) and str(cpu) in str(error.value)
    shim = wsl_executables(".local/bin/llama-server")
    assert find(None) == str(shim)


@pytest.mark.parametrize("model_source", ["flag", "environment"])
def test_installer_pins_discovered_build_for_a_service_with_a_clean_path(
    model_source, wsl_executables, tmp_path, monkeypatch, capsys,
):
    root = Path(__file__).resolve().parents[1]
    repo = tmp_path / "clone"
    ops = repo / "ops"
    ops.mkdir(parents=True)
    for name in ("install-wsl.py", "jobagent.service"):
        shutil.copyfile(root / "ops" / name, ops / name)
    (repo / ".env").touch()
    model = tmp_path / "test model.gguf"
    model.touch()
    server = wsl_executables("llama.cpp/llama-b13132/llama-server", "echo 'fixture server started'")
    wsl_executables("path/uv", 'exec "$JOBAGENT_LLAMA_SERVER" --version')
    for name in ("schtasks.exe", "wsl.exe", "powershell.exe", "systemctl"):
        wsl_executables("path/" + name)
    wsl_executables("path/wslpath", 'echo "$2"')
    wsl_executables("path/id", "echo owner")
    wsl_executables("path/whoami.exe", """echo '"owner","S-1-5-21-100"'""")
    monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    if model_source == "environment":
        monkeypatch.setenv("JOBAGENT_MODEL_PATH", str(model))
    runpy.run_path(str(ops / "install-wsl.py"))["install"](model if model_source == "flag" else None, None)
    assert f"Using llama-server at {server}" in capsys.readouterr().out
    unit = (tmp_path / "config/systemd/user/jobagent.service").read_bytes()
    assert unit == (ops / "jobagent.service").read_bytes()
    assert b"SuccessExitStatus=143" in unit.splitlines()
    start = tmp_path / ".local/share/jobagent/start"
    result = subprocess.run([str(start)], env={"PATH": "/nonexistent"}, check=True, text=True, capture_output=True)
    assert result.stdout.strip() == "fixture server started"
