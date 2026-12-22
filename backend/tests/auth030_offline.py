"""Run the session and settings regressions without using this machine's account state."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys

import pytest

from .regular_campaigns.offline_env import OfflineNetwork, configure


@contextmanager
def isolated_profile(runtime: Path):
    fixture_repo = runtime / "repo"
    configure(runtime, fixture_repo)
    profile = runtime / "profile"
    profile.mkdir()
    for key in tuple(os.environ):
        if key.endswith(("_API_KEY", "_ACCESS_TOKEN")) or key.startswith("HF_TOKEN"):
            os.environ.pop(key, None)
    home_expander = os.path.expanduser

    def isolated_expanduser(value):
        if isinstance(value, str) and (value == "~" or value.startswith(("~/", "~\\"))):
            return str(profile / value[2:]) if value != "~" else str(profile)
        return home_expander(value)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os.path, "expanduser", isolated_expanduser)
        patch.setattr(Path, "home", classmethod(lambda cls: profile))
        guard = OfflineNetwork()
        guard.install(patch)
        yield guard


def main(output: Path, release: bool = False):
    tests = Path(__file__).resolve().parent
    runtime = (output / "auth-backend").resolve()
    names = ["test_session_login_responsiveness.py", "test_studio_telegram.py", "test_openrouter_models.py"]
    if release:
        names.extend(["test_alpha_library_021.py", "test_dossier_watchlist_022.py"])
    with isolated_profile(runtime) as guard:
        result = pytest.main(["-q", "-p", "no:cacheprovider", "--basetemp", str(runtime / "pytest"),
                              *(str(tests / name) for name in names)])
    (output / "auth-backend.json").write_text(json.dumps({
        "exit": int(result), "network_attempts": len(guard.attempts), "isolated_profile": True,
    }, indent=2), encoding="utf-8")
    if guard.attempts:
        raise RuntimeError("US6 backend check attempted a network connection.")
    return result


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]).resolve(), "--release" in sys.argv[2:]))
