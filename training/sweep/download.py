"""Fetch pinned public files only. No Hugging Face credentials or auto-updates."""
import argparse
from hashlib import file_digest
import json
import os
from pathlib import Path
import subprocess
import tarfile
import time

ASSETS = json.loads(Path(__file__).with_name("assets.json").read_bytes())
ROOT = Path(".sweep")


def verify(file, size, expected):
    if file.stat().st_size != size:
        raise ValueError(f"Unexpected file size for {file}")
    with file.open("rb") as f:
        if file_digest(f, "sha256").hexdigest() != expected:
            raise ValueError(f"Checksum mismatch for {file}")


def fetch(url, file, size, expected):
    file.parent.mkdir(parents=True, exist_ok=True)
    if not file.exists():
        part = file.with_suffix(file.suffix + ".part")
        time.sleep(1)
        if not part.exists() or part.stat().st_size < size:
            subprocess.run(["curl", "-q", "--proto", "=https", "--proto-redir", "=https",
                            "--fail", "--silent", "--show-error", "--location", "--retry", "3",
                            "--retry-delay", "5", "--connect-timeout", "30", "--speed-limit", "1000",
                            "--speed-time", "90", "--continue-at", "-", "--user-agent",
                            "jobagent-stage-a/1.0 (local model evaluation)", "-o", str(part), url], check=True)
        verify(part, size, expected)
        part.rename(file)
    else:
        verify(file, size, expected)
    print("Verified", file, flush=True)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("targets", nargs="*", default=["runtime", *ASSETS["models"]])
    for name in parser.parse_args().targets:
        if name == "runtime":
            for archive, (size, checksum) in ASSETS["runtime"].items():
                file = ROOT / "runtime" / archive
                fetch("https://github.com/ggml-org/llama.cpp/releases/download/b13580/" + archive,
                      file, size, checksum)
                with tarfile.open(file) as data:
                    data.extractall(file.parent, filter="data")
        else:
            repo, rev, filename, size, checksum = ASSETS["models"][name]
            fetch(f"https://huggingface.co/{repo}/resolve/{rev}/{filename}",
                  ROOT / "models" / name / filename, size, checksum)


if __name__ == "__main__":
    main()
