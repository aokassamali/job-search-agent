"""Manage an on-demand llama.cpp process for evidence notes and historical Qwen research."""

from contextlib import contextmanager
import os
from pathlib import Path
import re
import shlex
import shutil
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


def _model_paths(project_dir):
    model = os.environ.get("JOBAGENT_MODEL_PATH", "").strip()
    binary = os.environ.get("JOBAGENT_LLAMA_SERVER")
    if project_dir is not None and not (model and binary):
        installed = _installed_model_paths(project_dir)
        model = model or installed.get("JOBAGENT_MODEL_PATH", "")
        binary = binary or installed.get("JOBAGENT_LLAMA_SERVER")
    return model, binary or "llama-server"


def _private(path: Path) -> bool:
    """Allow Ubuntu's group-writable per-user directories, but no shared writers."""
    info = path.stat()
    if info.st_uid not in {0, os.getuid()} or info.st_mode & 0o002:
        return False
    if not info.st_mode & 0o020:
        return True
    import grp
    import pwd
    try:
        group = grp.getgrgid(info.st_gid)
        owner = pwd.getpwuid(info.st_uid)
    except KeyError:
        return False
    return (owner.pw_gid == info.st_gid and group.gr_name == owner.pw_name
            and not set(group.gr_mem).difference({owner.pw_name}))


def _cuda_bundle(binary: str) -> Path | None:
    """llama.cpp Linux releases can distribute the plugin and CUDA libraries separately."""
    override = os.environ.get("JOBAGENT_CUDA_RUNTIME_DIR", "").strip()
    if override == "off":
        return None
    if override:
        bundle = Path(override).expanduser()
        if not bundle.is_absolute() or not bundle.is_dir() or ":" in str(bundle):
            raise ValueError("Set JOBAGENT_CUDA_RUNTIME_DIR to an absolute CUDA library directory or off.")
        return bundle
    executable = shutil.which(binary)
    if not executable:
        return None
    folder = Path(executable).resolve().parent
    if not re.fullmatch(r"llama-b\d+", folder.name) or not (folder / "libggml-cuda.so").is_file():
        return None
    # Never add an arbitrary search result, another build's runtime or a
    # shared writable directory to the dynamic loader's search path.
    if not _private(folder.parent):
        return None
    candidates = []
    for path in folder.parent.glob(f"cudart-{folder.name}-bin-ubuntu-cuda-*-x64"):
        match = re.fullmatch(r"cuda-(\d+)\.\d+-x64", path.name.split("-ubuntu-")[-1])
        if not match or path.is_symlink() or not path.is_dir() or ":" in str(path):
            continue
        if not _private(path):
            continue
        files = [path / f"lib{lib}.so.{match[1]}" for lib in ("cudart", "cublas", "cublasLt")]
        if all(f.is_file() and f.resolve().parent == path and _private(f) for f in files):
            candidates.append(path)
    return candidates[0] if len(candidates) == 1 else None


def _server_env(binary):
    env = os.environ.copy()
    bundle = _cuda_bundle(binary)
    if bundle:
        previous = env.get("LD_LIBRARY_PATH")
        env["LD_LIBRARY_PATH"] = str(bundle) + (os.pathsep + previous if previous else "")
    return env


def model_status(project_dir: Path) -> bool:
    """Use exactly the managed server's executable and runtime, without loading a GGUF."""
    _, binary = _model_paths(project_dir)
    env = _server_env(binary)
    if env.get("LD_LIBRARY_PATH") != os.environ.get("LD_LIBRARY_PATH"):
        print("Using the local CUDA runtime bundle for llama.cpp.")
    try:
        check = subprocess.run([binary, "--list-devices"], env=env, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=20)
    except subprocess.TimeoutExpired as exc:
        raise LocalModelError("llama-server did not list devices within 20 seconds.") from exc
    if check.returncode:
        raise LocalModelError(f"llama-server --list-devices failed with exit code {check.returncode}.")
    devices = check.stdout.partition("Available devices:")[2].strip()
    if not devices or devices.startswith("(none)"):
        print("No accelerator reported by llama-server. Check the CUDA runtime directory before triage.")
        return False
    print("Available devices", devices, sep="\n")
    return True


@contextmanager
def model_server(settings: TriageSettings, *, project_dir: Path | None = None, benchmark: bool | None = None,
                 embedding_batch: int | None = None, context: int = 8192, remaining=None):
    if embedding_batch is not None and benchmark is not False:
        raise ValueError("Embedding extraction requires a dedicated offline scoring process.")
    model, binary = _model_paths(project_dir)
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
            binary,
            "-m", str(path), "--host", endpoint.hostname, "--port", str(endpoint.port or 80),
            "-ngl", "99", "-np", str(settings.parallel_slots), "-c", str(context * settings.parallel_slots),
            "--reasoning", "on" if benchmark else "off",
        ]
        if embedding_batch is not None:
            command.extend(["--embedding", "--pooling", "last", "-b", str(embedding_batch),
                            "-ub", str(embedding_batch)])
        if benchmark:
            command.extend(["--reasoning-format", "deepseek", "--reasoning-budget", str(THINKING_TOKENS)])
        # Keep CLI stdout available for the JSON report even if the server logs there.
        child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=2, env=_server_env(binary))
        try:
            deadline = time.monotonic() + 180
            while child.poll() is None:
                try:
                    if client.get(url).is_success:
                        break
                except httpx.RequestError:
                    pass
                if time.monotonic() >= deadline or (remaining and remaining() <= 0):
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
