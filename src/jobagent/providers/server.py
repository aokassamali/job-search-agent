"""Manage an on-demand llama.cpp process for triage and digest replay."""

from contextlib import contextmanager
import os
from pathlib import Path
import shlex
import subprocess
import time
from urllib.parse import urlsplit

import httpx

from jobagent.pipeline.triage import TriageSettings
from jobagent.providers.local import LocalModelError, THINKING_TOKENS


def _installed_model_paths(project_dir: Path) -> dict[str, str]:
    """Read the literal paths written by ops/install-wsl.py for this checkout."""
    launcher = Path.home() / ".local/share/jobagent/start"
    try:
        words = shlex.split(launcher.read_text(encoding="utf-8"), comments=True)
    except (OSError, UnicodeError, ValueError):
        return {}
    if len(words) < 5 or words[:3] != ["set", "-eu", "cd"]:
        return {}
    if Path(words[3]) not in (project_dir.resolve(), Path.cwd()):
        return {}
    paths = {}
    index = 4
    while index + 1 < len(words) and words[index] == "export":
        key, sep, value = words[index + 1].partition("=")
        if sep and key in {"JOBAGENT_MODEL_PATH", "JOBAGENT_LLAMA_SERVER"} and Path(value).is_absolute():
            paths[key] = value
        index += 2
    return paths


@contextmanager
def model_server(settings: TriageSettings, *, project_dir: Path | None = None, benchmark: bool | None = None):
    model = os.environ.get("JOBAGENT_MODEL_PATH", "").strip()
    binary = os.environ.get("JOBAGENT_LLAMA_SERVER")
    if project_dir is not None and not (model and binary):
        installed = _installed_model_paths(project_dir)
        model = model or installed.get("JOBAGENT_MODEL_PATH", "")
        binary = binary or installed.get("JOBAGENT_LLAMA_SERVER")
    if not model:
        if benchmark is not None:
            raise LocalModelError("The comparison needs the installed WSL GGUF or JOBAGENT_MODEL_PATH.")
        try:
            yield
        except LocalModelError as error:
            if project_dir is None or not isinstance(error.__cause__, httpx.ConnectError):
                raise
            raise LocalModelError(
                f"{error} To start the model on demand, set JOBAGENT_MODEL_PATH to the GGUF "
                "and JOBAGENT_LLAMA_SERVER to the executable in .env. "
                "Omit --replay to inspect the saved scores without the model."
            ) from error
        return

    endpoint = urlsplit(settings.base_url)
    url = f"{settings.base_url}/models"
    with httpx.Client(timeout=2, trust_env=False) as client:
        try:
            response = client.get(url)
        except httpx.ConnectError:
            response = None
        if response is not None:
            if benchmark is not None:
                raise LocalModelError("Comparison needs an idle llama-server port. The existing server was left running.")
            # An existing listener owns this port, including while it loads a model.
            # Let normal model discovery report the result, and leave that process alone.
            yield
            return
        path = Path(model).expanduser()
        if not path.is_file():
            raise ValueError("JOBAGENT_MODEL_PATH must point to a readable GGUF in WSL.")
        if endpoint.scheme != "http" or endpoint.path != "/v1":
            raise ValueError("Managed llama-server needs a local http://host:port/v1 base_url.")
        command = [
            binary or "llama-server",
            "-m", str(path), "--host", endpoint.hostname, "--port", str(endpoint.port or 80),
            "-ngl", "99", "-np", str(settings.parallel_slots), "-c", str(8192 * settings.parallel_slots),
            "--reasoning", "on" if benchmark else "off",
        ]
        if benchmark:
            command.extend(["--reasoning-format", "deepseek", "--reasoning-budget", str(THINKING_TOKENS)])
        # Keep CLI stdout available for the JSON report even if the server logs there.
        child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=2)
        try:
            deadline = time.monotonic() + 180
            while child.poll() is None:
                try:
                    if client.get(url).is_success:
                        break
                except httpx.RequestError:
                    pass
                if time.monotonic() >= deadline:
                    raise LocalModelError("llama-server did not become ready within 180 seconds.")
                time.sleep(1)
            if child.poll() is not None:
                raise LocalModelError(f"llama-server exited during startup (code {child.returncode}). Check its log.")
            yield
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
