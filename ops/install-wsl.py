"""Install the user service and a Windows logon task from the owner's WSL clone."""

import argparse
import csv
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET


def windows_task(sid: str, distribution: str, user: str, wsl: str, powershell: str) -> bytes:
    task = ET.Element("Task", version="1.3", xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task")
    trigger = ET.SubElement(ET.SubElement(task, "Triggers"), "LogonTrigger")
    ET.SubElement(trigger, "UserId").text = sid
    principal = ET.SubElement(ET.SubElement(task, "Principals"), "Principal", id="Owner")
    for key, value in (("UserId", sid), ("LogonType", "InteractiveToken"), ("RunLevel", "LeastPrivilege")):
        ET.SubElement(principal, key).text = value
    settings = ET.SubElement(task, "Settings")
    for key, value in (("MultipleInstancesPolicy", "IgnoreNew"), ("DisallowStartIfOnBatteries", "false"),
                       ("StopIfGoingOnBatteries", "false"), ("StartWhenAvailable", "true"),
                       ("ExecutionTimeLimit", "PT0S")):
        ET.SubElement(settings, key).text = value
    restart = ET.SubElement(settings, "RestartOnFailure")
    ET.SubElement(restart, "Interval").text = "PT1M"
    ET.SubElement(restart, "Count").text = "10"
    action = ET.SubElement(ET.SubElement(task, "Actions", Context="Owner"), "Exec")
    ET.SubElement(action, "Command").text = powershell
    # Keep a foreground WSL client connected without leaving a console window on the desktop.
    argv = [wsl, "--distribution", distribution, "--user", user, "--exec", "/bin/sh", "-c",
        "systemctl --user start jobagent.service && exec /bin/sleep infinity",
    ]
    literals = " ".join("'" + arg.replace("'", "''") + "'" for arg in argv)
    command = f"& {literals}; exit $LASTEXITCODE"
    ET.SubElement(action, "Arguments").text = subprocess.list2cmdline(
        ["-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", command])
    return ET.tostring(task, encoding="utf-16", xml_declaration=True)


def launcher(repo: Path, uv: str, model: Path | None, server: str | None) -> str:
    lines = ["#!/bin/sh", "set -eu", f"cd {shlex.quote(str(repo))}"]
    if model is not None:
        lines.append(f"export JOBAGENT_MODEL_PATH={shlex.quote(str(model))}")
    if server is not None:
        lines.append(f"export JOBAGENT_LLAMA_SERVER={shlex.quote(server)}")
    lines.append("exec " + shlex.join([uv, "run", "--no-sync", "--env-file", ".env", "jobagent", "serve"]))
    return "\n".join(lines) + "\n"


def required(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise ValueError(f"Could not find {name} on your WSL PATH.")
    return path


def winpath(path: Path) -> str:
    return subprocess.check_output(["wslpath", "-w", str(path)], text=True).strip()


def install(model: Path | None, server: str | None) -> None:
    repo = Path(__file__).resolve().parents[1]
    distro = os.environ.get("WSL_DISTRO_NAME")
    if not distro:
        raise ValueError("Run the installer in the Ubuntu WSL distribution that holds the clone.")
    if not (repo / ".env").is_file():
        raise ValueError("Set up the clone's .env using docs/discord.md first.")
    if model:
        model = model.expanduser().resolve(strict=True)
        if not model.is_file():
            raise ValueError("--model must be a GGUF file.")
        server = required(server or "llama-server")
    if server:
        server = str(Path(required(server)).absolute())
    uv = required("uv")
    tasks = required("schtasks.exe")
    wsl = winpath(Path(required("wsl.exe")))
    powershell = winpath(Path(required("powershell.exe")))
    who = subprocess.check_output([required("whoami.exe"), "/user", "/fo", "csv", "/nh"])
    sid = next(csv.reader([who.decode(errors="replace").strip()]))[-1].strip()
    if not re.fullmatch(r"S-1-[0-9-]+", sid):
        raise ValueError("Windows did not return the signed-in user's SID.")
    if subprocess.run(["systemctl", "--user", "show-environment"], stdout=subprocess.DEVNULL).returncode:
        raise ValueError("Enable systemd in this WSL distribution first. See docs/scheduling.md.")
    state_dir = Path.home() / ".local/share/jobagent"
    state_dir.mkdir(parents=True, exist_ok=True)
    start = state_dir / "start"
    start.write_text(launcher(repo, uv, model, server), encoding="utf-8")
    start.chmod(0o700)
    unit_dir = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd/user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(repo / "ops/jobagent.service", unit_dir / "jobagent.service")
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "--user", "enable", "jobagent.service"], check=True)
    subprocess.run(["systemctl", "--user", "restart", "jobagent.service"], check=True)
    name = f"Job Search Agent ({distro})"
    user = subprocess.check_output(["id", "-un"], text=True).strip()
    with tempfile.TemporaryDirectory() as directory:
        xml = Path(directory) / "jobagent.xml"
        xml.write_bytes(windows_task(sid, distro, user, wsl, powershell))
        subprocess.run([tasks, "/Create", "/TN", name, "/XML", winpath(xml), "/F"], check=True)
    subprocess.run([tasks, "/Run", "/TN", name], check=True)
    print(f"Started jobagent.service and registered the Windows logon task {name}.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, help="Local GGUF to start on demand")
    parser.add_argument("--llama-server", help="Path to the Ubuntu llama-server executable")
    args = parser.parse_args()
    try:
        install(args.model, args.llama_server)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(f"Installation did not finish. {error}")
