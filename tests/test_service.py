import asyncio
from datetime import UTC, datetime
import os
from pathlib import Path
import runpy
import socket
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock
import xml.etree.ElementTree as ET

import pytest

from jobagent.cli import main
from jobagent.discord_bot import DiscordSettings
from jobagent.pipeline.fetch import FetchResult
from jobagent.pipeline.triage import TriageSettings
from jobagent.providers.local import LocalModelError
from jobagent.providers.server import model_server
from jobagent.scheduler import Pipeline
from jobagent.service import _run


def test_managed_server_starts_on_demand_reuses_existing_listener_and_closes_on_failure(tmp_path, monkeypatch):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    model = tmp_path / "test model.gguf"
    model.touch()
    executable = tmp_path / "fixture server"
    executable.write_text(f"#!{sys.executable}\n" + """from http.server import BaseHTTPRequestHandler, HTTPServer
import os, pathlib, sys
class Model(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"data":[{"id":"fixture"}]}')
args = sys.argv
pathlib.Path(args[args.index('-m') + 1]).write_text(str(os.getpid()))
HTTPServer((args[args.index('--host') + 1], int(args[args.index('--port') + 1])), Model).serve_forever()
""")
    executable.chmod(0o700)
    monkeypatch.setenv("JOBAGENT_MODEL_PATH", str(model))
    monkeypatch.setenv("JOBAGENT_LLAMA_SERVER", str(executable))
    settings = TriageSettings(f"http://127.0.0.1:{port}/v1", None, 2, 5)
    with pytest.raises(ValueError, match="fixture scoring error"), model_server(settings):
        pid = int(model.read_text())
        with model_server(settings):
            assert int(model.read_text()) == pid
        os.kill(pid, 0)
        raise ValueError("fixture scoring error")
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    monkeypatch.setenv("JOBAGENT_LLAMA_SERVER", "/bin/false")
    with pytest.raises(LocalModelError, match="exited during startup"), model_server(settings):
        pytest.fail("child never became ready")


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
    monkeypatch.setattr("jobagent.scheduler.fetch_boards", lambda db, boards: [FetchResult(b) for b in boards])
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
        contents.append(params.payload["embeds"][0]["description"])
        return {"id": "1000", "type": 0, "content": "", "author": author, "embeds": params.payload["embeds"]}

    monkeypatch.setattr("discord.http.HTTPClient.send_message", send)
    command = ["--data-dir", str(database.parent), "run", "--config", str(sample_data.parent / "config.yaml")]
    assert main(command) == main(command) == 0
    assert contents == ["No qualifying picks today."]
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
