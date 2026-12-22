"""Run the offline Ops Center MCP transport over newline-delimited stdio.

The trusted launcher supplies KATYUSHA_MCP_CALLERS (JSON mapping opaque
credentials to objects with caller_id and capabilities) and selects one with
KATYUSHA_MCP_STDIO_TOKEN. KATYUSHA_MCP_REGION may carry the trusted launcher’s
selected context. Otherwise the service resolves a single saved 021 region.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from contextlib import redirect_stdout
from pathlib import Path

_LOG = logging.getLogger(__name__)


def _cached_identity():
    """Read verified profile metadata without loading the native session."""
    secrets = Path.home() / "secrets"
    try:
        profile = json.loads((secrets / "brain-profile.json").read_text(encoding="utf-8"))
        if profile["session_mtime"] != (secrets / "session.pkl").stat().st_mtime:
            return None
        account = profile["user_id"]
        if not isinstance(account, str) or re.fullmatch(r"[A-Za-z0-9_-]{1,128}", account) is None:
            return None
    except (OSError, ValueError, KeyError, TypeError):
        return None
    from app.memetic.identity import windows_sid

    selection = os.environ.get("KATYUSHA_MCP_REGION")
    return (account, windows_sid(), selection) if selection else (account, windows_sid())


def main() -> int:
    output = sys.stdout.buffer
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, force=True)
    with redirect_stdout(sys.stderr):
        try:
            from app.core.config import get_settings
            from app.ops_center import MCPServer, OpsCenterService, serve_stdio
            from app.ops_center.mcp_server import load_callers

            callers = load_callers()
            if not get_settings().db_path.is_file():
                raise ValueError("The local Ops Center database is unavailable.")
            service = OpsCenterService(identity_provider=_cached_identity, session_generation_provider=lambda: None)
            server = MCPServer(service, credentials=callers)
            serve_stdio(server, sys.stdin.buffer, output, credential=os.environ.get("KATYUSHA_MCP_STDIO_TOKEN"))
        except BrokenPipeError:
            return 0
        except Exception:
            _LOG.error("Local MCP startup, authentication or transport failed.")
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
