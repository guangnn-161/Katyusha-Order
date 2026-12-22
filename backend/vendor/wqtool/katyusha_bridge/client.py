"""Grand Order's Regular client, backed by the controlling Katyusha peer."""
from __future__ import annotations

import re
from types import SimpleNamespace

import numpy as np

from ..benchmark import digest
from ..client import API, BrainRateLimited, BrainUnavailable, SessionGone, simulation_receipt


class RemoteClient:
    """Only operations used by the Regular worker. No credentials, login or raw HTTP."""

    katyusha_regular = True

    def __init__(self, peer, account, session_epoch, *, run_id="", controller_revision=1):
        self.peer, self.account, self.session_epoch = peer, account, session_epoch
        self.run_id, self.controller_revision = run_id, controller_revision
        self.closed = False

    def close(self):
        self.closed = True

    def _call(self, operation, *, timeout=60, **args):
        if self.closed:
            raise RuntimeError("Katyusha client closed.")
        body = {"account_scope": self.account, "session_epoch": self.session_epoch,
                "controller_revision": self.controller_revision, "run_id": self.run_id, "args": args}
        try:
            response = self.peer.call("brain." + operation, body, timeout=timeout)
        except (OSError, RuntimeError, ValueError):
            # Only a real HTTP 401 can release an intent back to queued.
            raise BrainUnavailable("Katyusha transport interrupted.") from None
        if response.get("error") == "rate_limited":
            raise BrainRateLimited("BRAIN query rate limited.")
        if response.get("error") == "brain_session":
            raise SessionGone("BRAIN session unavailable.", status=response.get("status"))
        if "error" in response or "data" not in response:
            raise BrainUnavailable("Katyusha cannot verify this operation.")
        return response["data"]

    def _response(self, operation, **args):
        record = self._call(operation, **args)
        if record is None:
            return None
        headers = {key: record[src] for key, src in (
            ("Retry-After", "retry_after"), ("X-Ratelimit-Remaining", "remaining"),
            ("X-Ratelimit-Reset", "reset")) if src in record}
        if record.get("receipt"):
            headers["Location"] = simulation_receipt(record["receipt"])
        status = record["status"]
        return SimpleNamespace(status_code=status, ok=200 <= status < 400,
                               headers=headers, json=lambda: record.get("body"))

    def settings_catalog(self):
        return self._call("settings")

    def regular_operators(self):
        return set(self._call("operators"))

    def datasets(self, region, universe, delay):
        return self._call("datasets", region=region, universe=universe, delay=delay)

    def fields(self, dataset, region, universe, delay):
        return self._call("fields", dataset=dataset, region=region, universe=universe, delay=delay)

    def simulation_payload(self, expr, region, universe, delay, neutralization, *, decay=0):
        return self._call("payload", expr=expr, region=region, universe=universe, delay=delay,
                          neutralization=neutralization, decay=decay)

    def quality_preflight(self, phase, profile, payloads):
        # A full preflight can scan a large local alpha history before any BRAIN POST.
        return self._call("quality_preflight", timeout=600, phase=phase, profile=profile, payloads=payloads)

    def quality_refinements(self, phase, profile):
        return self._call("quality_refinements", phase=phase, profile=profile)

    def post_reserved(self, payloads, *, group_id, attempt, payload_digest):
        if (not self.run_id or type(attempt) is not int or attempt < 1
                or not re.fullmatch(r"[0-9a-f]{64}", group_id) or digest(payloads) != payload_digest
                or not 1 <= len(payloads) <= 10 or any(
                    p.get("type") != "REGULAR" or p["settings"].get("nanHandling") != "ON"
                    for p in payloads)):
            raise RuntimeError("Invalid Regular group reservation.")
        try:
            reply = self._response("post_group", group_id=group_id, attempt=attempt,
                                   payloads=payloads, payload_digest=payload_digest)
            if reply is None:
                raise RuntimeError("Missing simulation response.")
            return reply
        except (KeyError, ValueError, TypeError, AttributeError):
            raise RuntimeError("Unverified simulation response.") from None

    def simulation_status(self, location):
        identifier = simulation_receipt(location).rstrip("/").rsplit("/", 1)[1]
        return self._response("poll", kind="simulations", identifier=identifier)

    def bounded_get(self, path, deadline, clock):
        match = re.fullmatch(r"/(alphas|simulations)/([A-Za-z0-9_-]+)/?", path.removeprefix(API))
        if not match:
            raise ValueError("Expected a BRAIN simulation receipt or alpha ID.")
        remaining = min(45, deadline - clock())
        if remaining <= 0:
            return None
        return self._response("poll", kind=match[1], identifier=match[2],
                              remaining=remaining, timeout=remaining + 1)

    def alpha_result(self, alpha_id):
        return self._call("alpha", identifier=alpha_id)

    def pnl(self, aid):
        data = self._call("pnl", identifier=aid, timeout=180)
        return None if data is None else (data[0], np.asarray(data[1], dtype=float))

    def pnl_status(self, aid, deadline, clock):
        remaining = min(45, deadline - clock())
        if remaining <= 0:
            return None
        return self._response("pnl_status", identifier=aid, remaining=remaining, timeout=remaining + 1)

    def recheck(self, aid):
        return self._response("recheck", identifier=aid, timeout=17)

    def check(self, aid, max_wait=45):
        return self._call("check", identifier=aid, max_wait=max_wait, timeout=max_wait + 120)

    def active(self):
        return self._call("active")
