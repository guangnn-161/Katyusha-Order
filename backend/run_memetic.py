"""Start the local Regular worker with its authenticated pipe bootstrap."""
import sys
from pathlib import Path


if __name__ == "__main__":
    backend = Path(__file__).resolve().parent
    sys.path.insert(0, str(backend / "vendor"))
    from wqtool.katyusha_bridge.runner import serve

    raise SystemExit(serve(backend.parent))
