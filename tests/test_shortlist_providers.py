import json
from pathlib import Path
import sys

import pytest

from jobagent.pipeline.ranking import ReviewInput, run_review
from jobagent.cli import main
from jobagent.providers import shortlist


def fake_cli(tmp_path, monkeypatch, name, body):
    path = tmp_path / name
    path.write_text(f"#!{sys.executable}\nimport json, os, sys\nfrom pathlib import Path\n" + body)
    path.chmod(0o700)
    monkeypatch.setenv(f"JOBAGENT_{name.upper()}_BIN", str(path))
    return path


@pytest.mark.parametrize("name", ["codex", "claude"])
def test_installed_cli_receives_schema_and_stdin_without_agent_secrets(tmp_path, monkeypatch, name):
    record = tmp_path / "cli.json"
    for key in ("DISCORD_BOT_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY", "ANTHROPIC_API_KEY", "HEADCOUNT_LABS_API_KEY"):
        monkeypatch.setenv(key, "private-fixture-value")
    fake_cli(tmp_path, monkeypatch, name, f"""
args = sys.argv[1:]
if args == ["login", "status"]:
    print("Logged in using ChatGPT", file=sys.stderr)
elif "auth" in args:
    print(json.dumps({{"loggedIn": True, "authMethod": "claude.ai"}}))
else:
    assert 'private-fixture-value' not in os.environ.values()
    schema = (json.loads(Path(args[args.index('--output-schema')+1]).read_text()) if '--output-schema' in args
              else json.loads(args[args.index('--json-schema')+1]))
    Path({str(record)!r}).write_text(json.dumps([args, str(Path.cwd()), sys.stdin.read(), schema]))
    output = {{"order": [22, 11]}}
    print(json.dumps(output if '--output-schema' in args else {{"subtype": "success", "structured_output": output}}))
""")
    result, order, _, flagged = run_review(name + "_cli", ReviewInput((11, 22), "synthetic input"))
    assert flagged == ()
    assert result == "ranked" and order == (22, 11)
    args, directory, stdin, schema = json.loads(record.read_text())
    assert stdin == "synthetic input" and not Path(directory).exists()
    assert schema["properties"]["order"]["items"]["enum"] == [11, 22]
    if name == "codex":
        assert args[args.index("--sandbox") + 1] == "read-only" and "--ignore-user-config" in args
        assert 'forced_login_method="chatgpt"' in args and "--ephemeral" in args
    else:
        assert args[args.index("--tools") + 1] == "" and "--strict-mcp-config" in args
        assert "mcp__*" in args and "--no-session-persistence" in args


@pytest.mark.parametrize(("name", "login"), [
    ("codex", "Logged in using an API key"), ("claude", '{"loggedIn":true,"authMethod":"api_key"}'),
])
def test_paid_key_login_is_rejected_before_inference(tmp_path, monkeypatch, name, login):
    fake_cli(tmp_path, monkeypatch, name, f"""
assert 'status' in sys.argv, "must stop after auth check"
print({login!r})
""")
    assert run_review(name + "_cli", ReviewInput((1, 2), "fixture"))[:2] == ("subscription sign-in required", (1, 2))


@pytest.mark.parametrize(("behavior", "expected"), [
    ("print('HTTP 429: secret-token-fixture', file=sys.stderr); sys.exit(1)", "rate limited"),
    ("print('invalid json')", "invalid response"),
    ("print('generic error with credentials', file=sys.stderr); sys.exit(3)", "CLI failed"),
])
def test_cli_failures_are_sanitized(tmp_path, monkeypatch, behavior, expected):
    fake_cli(tmp_path, monkeypatch, "codex", "if 'status' in sys.argv: print('Logged in using ChatGPT')\nelse: " + behavior)
    assert run_review("codex_cli", ReviewInput((1, 2), "fixture"))[:2] == (expected, (1, 2))


def test_missing_binary_and_timeout_keep_local_order(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBAGENT_CODEX_BIN", str(tmp_path / "missing"))
    assert run_review("codex_cli", ReviewInput((7, 3), "fixture"))[:2] == ("CLI unavailable", (7, 3))
    with pytest.raises(shortlist.ReviewFailure, match="timed out"):
        shortlist._run([sys.executable, "-c", "import time; time.sleep(10)"], "", tmp_path, {}, 0.05)


@pytest.mark.parametrize("response", [
    {"order": [1]}, {"order": [1, 1]}, {"order": [1, 9]}, {"order": [1, 2, 3]},
    {"order": [True, 2]}, {"order": [1.0, 2]}, {"order": ["1", 2]}, {"order": "12"},
    {"order": [1, 2], "reason": "invented evidence"}, {},
])
def test_requires_exact_permutation(monkeypatch, response):
    monkeypatch.setattr(shortlist, "complete", lambda *args: response)
    assert run_review("codex_cli", ReviewInput((1, 2), "fixture"))[:2] == ("invalid response", (1, 2))


@pytest.mark.parametrize("limit", [-1, 41, True, 2.5])
def test_daily_limit_is_bounded(tmp_path, limit):
    config = tmp_path / "config.yaml"
    config.write_text(json.dumps({"providers": {"shortlist": {"daily_call_limit": limit}}}))
    with pytest.raises(ValueError, match="0 to 40"):
        shortlist.ReviewSettings.load(config)


def test_status_checks_selected_sign_ins_without_inference_or_accessing_inventory(tmp_path, monkeypatch, capsys):
    config = tmp_path / "config.yaml"
    config.write_text(json.dumps({"providers": {"shortlist": {"backend": "codex_cli", "fallback": "claude_cli"}}}))
    monkeypatch.delenv("JOBAGENT_SHORTLIST_PROVIDER")
    monkeypatch.delenv("JOBAGENT_SHORTLIST_FALLBACK")
    fake_cli(tmp_path, monkeypatch, "codex", "assert sys.argv[1:] == ['login', 'status']\nprint('Logged in using ChatGPT')")
    fake_cli(tmp_path, monkeypatch, "claude", "assert 'status' in sys.argv\nprint('private-login-error', file=sys.stderr)\nsys.exit(1)")
    private = tmp_path / "no-inventory"
    assert main(["--data-dir", str(private), "ranker-status", "--config", str(config)]) == 1
    output = capsys.readouterr().out
    assert "codex_cli → claude_cli → local" in output and "codex_cli: signed in" in output
    assert "private-login-error" not in output and not private.exists()


@pytest.mark.parametrize("flags", [[True], [2], [1, 1], "1", None])
def test_invalid_flags_discard_the_entire_review(monkeypatch, flags):
    monkeypatch.setattr("jobagent.providers.shortlist.complete",
                        lambda *args: {"order": [2, 1], "verify": flags})
    status, order, _, verify = run_review("codex_cli", ReviewInput((1, 2), "fixture", (1,)))
    assert (status, order, verify) == ("invalid response", (1, 2), ())
