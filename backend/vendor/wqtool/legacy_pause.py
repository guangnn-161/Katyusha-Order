"""Account-scoped pause for the standalone Grand Order runner."""
from hashlib import sha256
from pathlib import Path


def _marker(root, account):
    key = sha256(account.encode()).hexdigest()[:16]
    return Path(root) / f"grand_order_runner_pause_{key}.flag"


def pause_requested(root, account):
    return _marker(root, account).is_file()


def set_paused(root, account, paused):
    flag = _marker(root, account)
    if paused:
        flag.parent.mkdir(parents=True, exist_ok=True)
        try:
            with flag.open("x"):
                pass
        except FileExistsError:
            if not flag.is_file():
                raise
    else:
        flag.unlink(missing_ok=True)
