"""Exercise the transfer allowlist and worker launch without SSH, credentials or a paid Pod."""
from hashlib import sha256
import json
import os
import shutil
import subprocess

import pytest


@pytest.mark.skipif(not shutil.which("bash"), reason="The upload helper runs under WSL Bash")
def test_runpod_helper_allowlist_and_results(tmp_path, sample_data):
    training = sample_data.parent / "training"
    folder = tmp_path/"data"/"experiments"/"trial"
    folder.mkdir(parents=True)
    for split in ("dev","holdout"):
        (folder/f"qlora-{split}.json").write_text("{}")
    fake = tmp_path/"bin"
    fake.mkdir()
    log = tmp_path/"checks"
    for program in ("ssh", "scp", "uv"):
        script = fake/program
        script.write_text('#!/bin/bash\necho "$(basename "$0") $*" >> "$LOG"\n'
                          'if [[ "$0" = */scp && "$*" = *":/workspace/"* && "${!#}" != *:* ]]; then\n'
                          '    printf test > "${!#}"\nfi\n')
        script.chmod(0o700)
    def call(action, name="trial", host="192.0.2.1"):
        return subprocess.run(["bash", str(training/"runpod.sh"), action, name, host, "5050"],
            cwd=tmp_path, env=dict(os.environ, PATH=str(fake)+":"+os.environ["PATH"], LOG=str(log)),
            text=True, capture_output=True)
    assert call("upload-dev", "../bad").returncode == 2
    assert call("upload-dev", host="foo; echo unsafe").returncode == 2
    assert not log.exists()
    assert call("upload-dev").returncode == 0
    sent = log.read_text()
    assert "qlora-dev.json" in sent and "nohup bash pod-task.sh 'dev'" in sent
    assert "qwen.py training/requirements.txt training/pod-task.sh" in sent
    assert not any(s in sent for s in ("holdout", "agent.db", ".env", "master_resume", " -r "))
    assert call("status").returncode == 0
    assert call("fetch-dev").returncode == 0
    assert call("upload-final").returncode == 0
    assert call("fetch-final").returncode == 0
    assert "qlora compare trial --final --results" in log.read_text()
    assert "qlora-holdout.json" in log.read_text()
    weights = {v: {f: sha256(b"test").hexdigest() for f in ("adapter_config.json", "adapter_model.safetensors")}
               for v in ("scores", "joint")}
    (folder/"qlora-dev-report.json").write_text(json.dumps({"lock": {"weights": weights}}))
    assert call("backup").returncode == 0
    assert len(list((folder/"adapter-backup").glob("*/*"))) == 4
