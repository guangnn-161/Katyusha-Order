"""Install guardrails before importing either application in the verification lab."""
import os
from pathlib import Path
import sys


def guard(lab):
    lab = Path(lab).resolve(strict=True)
    if (not lab.name.startswith("k020-") or Path.cwd().resolve() != lab or
            any(Path(os.environ[k]).resolve() != lab for k in
                ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "TMP", "TEMP")) or
            Path(os.environ["ACE_DATA_DIR"]).resolve() != lab / "data" or
            Path(os.environ["ACE_SESSION_FILE"]).resolve() != lab / "disabled.pkl"):
        raise RuntimeError("Unverified laboratory")

    def audit(event, args):
        if event in {"socket.connect", "socket.bind", "socket.getaddrinfo"}:
            host = args[0] if event == "socket.getaddrinfo" else args[1][0]
            if host not in ("localhost", "127.0.0.1", "::1"):
                raise PermissionError("Offline lab only")
        if event == "open" and isinstance(args[0], (str, bytes)):
            parts = Path(os.fsdecode(args[0])).parts
            if any(part.lower() in {"du_lieu", "session.pkl", "secrets", ".secrets", ".env",
                                    "accounts.local.toml", "vault"} for part in parts):
                raise PermissionError("Live data blocked")
        if event in {"os.system", "os.startfile", "winreg.SetValue"}:
            raise PermissionError("External operation blocked")
        if event == "subprocess.Popen" and Path(str(args[0])).stem.lower() not in {"python", "pythonw", "node", "esbuild"}:
            raise PermissionError("Unexpected subprocess")

    sys.addaudithook(audit)
