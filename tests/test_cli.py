import pytest

from jobagent.cli import main
from jobagent.db import SCHEMA_VERSION


def test_help_lists_the_planned_pipeline(capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["--help"])

    assert exit_info.value.code == 0
    output = capsys.readouterr().out
    for command in ("init", "status", "fetch", "filter", "triage", "select", "post", "run", "serve", "eval"):
        assert command in output.split()


def test_init_and_status(tmp_path, capsys):
    runtime_dir = tmp_path / "example-run"
    options = ["--data-dir", str(runtime_dir)]

    assert main([*options, "init"]) == 0
    assert main([*options, "status"]) == 0

    output = capsys.readouterr().out
    assert (runtime_dir / "agent.db").is_file()
    assert f"Database schema v{SCHEMA_VERSION}" in output
    assert " ".join(output.split()).endswith("jobs 0 job_scores 0 picks 0 feedback 0 runs 0")


def test_status_does_not_create_a_missing_database(tmp_path, capsys):
    runtime_dir = tmp_path / "missing"

    assert main(["--data-dir", str(runtime_dir), "status"]) == 1
    assert "Run jobagent init first" in capsys.readouterr().err
    assert not runtime_dir.exists()


def test_planned_command_exits_without_creating_state(tmp_path, capsys):
    runtime_dir = tmp_path / "missing"

    assert main(["--data-dir", str(runtime_dir), "eval"]) == 2
    assert "planned for milestone 11" in capsys.readouterr().err
    assert not runtime_dir.exists()


def test_post_uses_config_and_local_database(database, sample_data, monkeypatch):
    started = []
    monkeypatch.setattr("jobagent.cli.run_discord", lambda db, config, once: started.append((db, config, once)))
    config = sample_data.parent / "config.yaml"

    assert main(["--data-dir", str(database.parent), "post", "--config", str(config)]) == 0
    assert main(["--data-dir", str(database.parent), "post", "--once", "--config", str(config)]) == 0
    assert started == [(database, config, False), (database, config, True)]


def test_post_with_missing_token_explains_local_setup(database, monkeypatch, capsys):
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)

    assert main(["--data-dir", str(database.parent), "post"]) == 1
    assert "Set DISCORD_BOT_TOKEN in .env" in capsys.readouterr().err
