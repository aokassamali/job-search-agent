"""Own a llama.cpp process only when scheduled triage needs to start one."""

from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import time
from urllib.parse import urlsplit

import httpx

from jobagent.pipeline.triage import TriageSettings
from jobagent.providers.local import LocalModelError


@contextmanager
def model_server(settings: TriageSettings):
    model = os.environ.get("JOBAGENT_MODEL_PATH", "").strip()
    if not model:
        yield
        return

    endpoint = urlsplit(settings.base_url)
    url = f"{settings.base_url}/models"
    with httpx.Client(timeout=2, trust_env=False) as client:
        try:
            response = client.get(url)
        except httpx.ConnectError:
            response = None
        if response is not None:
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
            os.environ.get("JOBAGENT_LLAMA_SERVER") or "llama-server",
            "-m", str(path), "--host", endpoint.hostname, "--port", str(endpoint.port or 80),
            "-ngl", "99", "-np", str(settings.parallel_slots), "-c", str(8192 * settings.parallel_slots),
            "--reasoning", "off",
        ]
        child = subprocess.Popen(command, stdin=subprocess.DEVNULL)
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
