"""Windows Task Scheduler bridge for the existing Telegram runner."""
import json
from os import name
from pathlib import Path
import subprocess
from subprocess import TimeoutExpired, run
from time import time
from xml.etree import ElementTree

TASK_NAME = "Memetic Research Runner"
TASK_NS = {"task": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
RESTART_WINDOW = 10 * 60
MAX_STARTS = 4


def reserve_scheduled_start(path, *, now=None):
    """Limit a burst to one start and three retries despite the periodic trigger."""
    now = time() if now is None else now
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        recent = [value for value in saved if 0 <= now - value < RESTART_WINDOW]
    except (FileNotFoundError, TypeError, ValueError):
        recent = []
    if len(recent) >= MAX_STARTS:
        return False
    recent.append(now)
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps(recent), encoding="utf-8")
    pending.replace(path)
    return True


def runner_log_path():
    from .run_service import private_vault

    return private_vault("config").state_dir.parent / "telegram_runner.log"


def _schtasks(*args):
    return run(["schtasks.exe", *args, "/TN", TASK_NAME], capture_output=True, text=True,
               errors="replace", timeout=5, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def task_state(project):
    """Report the task for this exact checkout without starting anything."""
    if name != "nt":
        return "missing"
    try:
        result = _schtasks("/Query", "/XML")
        if result.returncode:
            return "missing"
        task = ElementTree.fromstring(result.stdout.lstrip("\ufeff"))
    except (OSError, TimeoutExpired, ElementTree.ParseError):
        return "unavailable"
    find = lambda key: task.findtext(key, default="", namespaces=TASK_NS)
    if find("task:Settings/task:Enabled").casefold() == "false":
        return "disabled"
    command = Path(find("task:Actions/task:Exec/task:Command"))
    args = find("task:Actions/task:Exec/task:Arguments")
    working_dir = Path(find("task:Actions/task:Exec/task:WorkingDirectory"))
    expected = project.parent / ".venv/Scripts/pythonw.exe"
    prefix = f'"{project / "telegram_runner.py"}" --live'
    if command != expected or working_dir != project.parent or not args.casefold().startswith(prefix.casefold() + " "):
        return "mismatch"
    return "enabled"


def request_start():
    try:
        result = _schtasks("/Run")
    except (OSError, TimeoutExpired) as error:
        raise RuntimeError("Windows chưa xác nhận yêu cầu mở runner.") from error
    if result.returncode:
        raise RuntimeError("Windows không mở được task Memetic Research Runner.")
