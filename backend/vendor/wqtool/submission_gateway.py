"""Account-pinned native reads and the single Alpha submit operation."""

import time
from dataclasses import dataclass

import requests

from .client import SessionGone, api_url
from .qualification import INFORMATIONAL, REQUIRED
from .simulation_queue import IDENTIFIER, delay_header, payload_matches
from .submission_store import day_bounds, native_timestamp


class BrainWait(RuntimeError):
    def __init__(self, reason, *, delay=0, auth=False, status=None):
        super().__init__(reason)
        self.delay, self.auth, self.status = delay, auth, status


@dataclass
class History:
    records: dict
    covered: bool


def alpha_path(alpha):
    if not isinstance(alpha, str) or not IDENTIFIER.fullmatch(alpha):
        raise ValueError("Invalid Alpha ID")
    return f"/alphas/{alpha}"


class SubmissionGateway:
    def __init__(self, client, account, *, clock=time.time):
        if not account or client.account != account:
            raise ValueError("BRAIN account mismatch")
        self.client, self.account, self.clock = client, account, clock

    def read(self, path, *, params=None, pending_ok=False):
        try:
            response = self.client.req("GET", path, raw_status=True, timeout=12, params=params)
        except SessionGone as exc:
            raise BrainWait(f"Phiên BRAIN (HTTP {exc.status})", auth=True, status=exc.status) from None
        except RuntimeError:
            raise BrainWait("Lỗi kết nối BRAIN", delay=60) from None
        wait = delay_header(response.headers.get("Retry-After"), self.clock())
        if pending_ok and response.status_code == 200 and wait:
            return None  # This candidate is pending. Continue reviewing the other candidates.
        if response.status_code == 429 or wait:
            raise BrainWait("BRAIN yêu cầu kiểm tra lại sau", delay=wait or 60)
        if response.status_code != 200:
            raise BrainWait(f"Đọc BRAIN HTTP {response.status_code}", delay=60)
        try:
            data = response.json()
        except ValueError:
            raise BrainWait("BRAIN trả dữ liệu chưa đọc được", delay=60) from None
        if not isinstance(data, dict):
            raise BrainWait("BRAIN trả dữ liệu chưa đọc được", delay=60)
        return data

    def verify(self):
        if self.read("/users/self").get("id") != self.account:
            raise BrainWait("Phiên BRAIN khác tài khoản đã cấu hình", auth=True)

    def submission_date(self, native, alpha):
        if native.get("id") != alpha or native.get("author") != self.account:
            return None
        if native.get("stage") != "OS" or native.get("status") not in {"ACTIVE", "INACTIVE", "DEACTIVATED"}:
            return None
        try:
            submitted = native_timestamp(native.get("dateSubmitted"))
        except (ValueError, TypeError, OverflowError):
            return None
        return submitted if submitted <= self.clock() + 60 else None

    def history(self, day):
        """Validate the dated prefix of the unfiltered, descending native history."""
        start, end = day_bounds(day)
        records, seen = {}, set()
        last, count, offset = float("inf"), None, 0
        first = None
        covered = False
        limit = 50
        for _ in range(20):
            page = self.read("/users/self/alphas", params={"limit": limit, "offset": offset,
                                                          "order": "-dateSubmitted"})
            rows, total = page.get("results"), page.get("count")
            if type(total) is not int or total < 0 or (count is not None and count != total):
                return History(records, False)
            if not isinstance(rows, list) or len(rows) > limit or offset + len(rows) > total:
                return History(records, False)
            if first is None:
                first = rows
            count = total
            boundary = False
            for native in rows:
                if not isinstance(native, dict) or not isinstance(native.get("id"), str):
                    return History(records, False)
                alpha = native["id"]
                submitted = self.submission_date(native, alpha)
                if submitted is None:
                    # An undated row is safe only after finding the older dated boundary.
                    if native.get("dateSubmitted") is not None or last >= start:
                        return History(records, False)
                    continue
                if submitted > last or alpha in seen or not IDENTIFIER.fullmatch(alpha):
                    return History(records, False)
                last = submitted
                seen.add(alpha)
                boundary |= submitted < start
                if start <= submitted < end:
                    records[alpha] = submitted
            offset += len(rows)
            if boundary or (offset == count and count < 10000):
                covered = True
                break
            if not rows:
                break
        if covered:
            # Offset pagination may move during a manual submit. Re-read the head.
            head = self.read("/users/self/alphas", params={"limit": limit, "offset": 0,
                                                          "order": "-dateSubmitted"})
            def signature(rows):
                return [(a.get("id"), a.get("dateSubmitted")) for a in rows
                        if isinstance(a, dict)] if isinstance(rows, list) else None
            covered = head.get("count") == count and signature(head.get("results")) == signature(first)
        return History(records, covered)

    def inspect(self, alpha, payload, require_pyramid):
        native = self.read(alpha_path(alpha))
        submitted = self.submission_date(native, alpha)
        if submitted is not None:
            return "ALREADY_SUBMITTED", "BRAIN đã xác nhận submit", submitted
        if not payload_matches(payload, native, self.account, alpha):
            return "INELIGIBLE", "Chủ sở hữu hoặc payload không khớp", None
        if native.get("stage") != "IS" or native.get("status") != "UNSUBMITTED" or native.get("dateSubmitted"):
            return "INELIGIBLE", "Trạng thái BRAIN chưa cho phép gửi", None
        response = self.read(alpha_path(alpha) + "/check", pending_ok=True)
        if response is None:
            return "PENDING", "BRAIN đang xử lý kiểm tra", None
        metrics = response.get("is")
        checks = metrics.get("checks") if isinstance(metrics, dict) else None
        if not isinstance(checks, list):
            return "INELIGIBLE", "Thiếu kết quả gate BRAIN", None
        gates = {}
        for check in checks:
            if not isinstance(check, dict) or not isinstance(check.get("name"), str):
                return "INELIGIBLE", "Gate BRAIN chưa xác minh", None
            name = check["name"]
            if name in gates:
                return "INELIGIBLE", f"Gate lặp: {name}" if name in REQUIRED else "Gate BRAIN bị lặp", None
            gates[name] = check.get("result")
        required = REQUIRED | ({"MATCHES_PYRAMID"} if require_pyramid else set())
        assessed = required | (gates.keys() - INFORMATIONAL)
        for name in sorted(assessed):
            result = gates.get(name)
            if result != "PASS":
                label = name if name in required else "Gate bổ sung"
                return ("PENDING" if result == "PENDING" else "INELIGIBLE",
                        f"{label}: {result if result in ('PENDING','FAIL','ERROR','WARNING') else 'thiếu PASS'}", None)
        return "SUBMITTABLE", "PASS", None

    def post(self, alpha):
        """One authenticated POST, no retries or redirects."""
        url = api_url(alpha_path(alpha) + "/submit")
        with self.client._lock:
            if self.client._closed or self.client.account != self.account:
                raise BrainWait("Phiên BRAIN đã đổi", auth=True)
            session = self.client.s
            retry = session.get_adapter(url).max_retries
            if retry.total not in (0, False):
                raise BrainWait("Transport POST có cấu hình retry")
            try:
                response = session.request("POST", url, allow_redirects=False, timeout=20)
            except requests.RequestException:
                return "RECONCILE", "Mất phản hồi POST", 30
        if response.status_code in (400, 422):
            return "REJECTED", f"BRAIN từ chối (HTTP {response.status_code})", 0
        delay = delay_header(response.headers.get("Retry-After"), self.clock())
        return "RECONCILE", f"Đợi xác nhận POST HTTP {response.status_code}", delay

    def reconcile(self, alpha):
        native = self.read(alpha_path(alpha))
        submitted = self.submission_date(native, alpha)
        if submitted is not None:
            return "CONFIRMED", "BRAIN đã xác nhận đúng Alpha ID và thời điểm submit", submitted
        status = self.read(alpha_path(alpha) + "/submit")
        if (native.get("id") == alpha and native.get("author") == self.account
                and status.get("alphaId") == alpha and status.get("status") == "REJECTED"
                and native.get("dateSubmitted") is None):
            return "REJECTED", "BRAIN xác nhận yêu cầu bị từ chối", None
        return "RECONCILE", "BRAIN chưa xác nhận kết quả submit", None
