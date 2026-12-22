"""Classify resolved failure evidence and project factual and qualitative reports."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
import json
import re


RULE_VERSION = 1
EXCERPT_LIMIT = 512
UNCLASSIFIED_WARNING = "Không dùng để nhận định nghiên cứu"
_RESEARCH = "RESEARCH_HYPOTHESIS"
_PLATFORM = "PLATFORM_PERMISSION_RULE"
_TECHNICAL = "TECHNICAL_NOISE"
_UNCLASSIFIED = "UNCLASSIFIED"
_PLATFORM_CODES = frozenset({
    "OPERATOR_DENIED", "DATASET_ACCESS_DENIED", "DATASET_DENIED", "DATASET_PERMISSION_DENIED",
    "PARAM_SIGNATURE", "UNIT_TYPE",
})
_TECHNICAL_CODES = frozenset({"429", "HTTP_429", "RATE_LIMIT", "TIMEOUT", "NETWORK", "CONNECTION_LOSS",
                              "CONNECTION_LOST", "CONNECTION_RESET", "CONNECTION_ERROR"})
_INTERPRETATIONS = {
    "LOW_SHARPE": "Tín hiệu có thể chưa ổn định qua các giai đoạn. Hãy đối chứng trên mẫu độc lập.",
    "LOW_FITNESS": "Hiệu quả của tín hiệu có thể chưa bền khi xét cùng mức giao dịch. Hãy kiểm tra giả thuyết này trên mẫu khác.",
    "LOW_SUB_UNIVERSE_SHARPE": "Tín hiệu có thể kém bền trong nhóm cổ phiếu hẹp hơn. Hãy đối chứng độ phủ và tính ổn định trong nhóm đó.",
}
_KNOWN_CHECKS = frozenset(_INTERPRETATIONS) | {
    "CONCENTRATED_WEIGHT", "HIGH_TURNOVER", "LOW_TURNOVER", "LOW_2Y_SHARPE", "IS_LADDER_SHARPE",
    "SELF_CORRELATION", "PROD_CORRELATION", "DATA_DIVERSITY", "REGULAR_SUBMISSION",
    "UNITS", "MATCHES_COMPETITION", "MATCHES_THEMES", "MATCHES_PYRAMID",
}
_ASCII_DIGIT = re.compile(r"[0-9]")
_SECRET_KEY = (
    r"(?:authorization|proxy[-_ ]?authorization|set[-_ ]?cookie|cookies?|"
    r"(?:[\w-]+[-_])?(?:password|passwd|token|api[-_ ]?key|secret|credentials?)|"
    r"(?:access|refresh|auth|session|id|csrf|xsrf)[-_ ]?token|session(?:[-_ ]?(?:id|key))?|"
    r"pwd|x[-_ ]?api[-_ ]?key|x[-_ ]?auth[-_ ]?token)"
)
_SECRET_FIELD = re.compile(_SECRET_KEY, re.IGNORECASE)
_CREDENTIAL = re.compile(
    rf"(?<![\w-]){_SECRET_KEY}[\"']?\s*[:=]\s*\S"
    r"|\bBearer\s+[A-Za-z0-9._~+/=-]+"
    r"|\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"
    r"|[a-z][a-z0-9+.-]*://[^\s/:@]+:[^\s/@]+@"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----",
    re.IGNORECASE,
)


def _code(value):
    if type(value) is int:
        return str(value)
    if isinstance(value, str) and not _CREDENTIAL.search(value):
        normalized = re.sub(r"[\s-]+", "_", value.strip().upper())
        if re.fullmatch(r"[A-Z0-9_]+", normalized):
            return normalized
    return None


def _check_code(value):
    if isinstance(value, str) and value.strip() and not _CREDENTIAL.search(value):
        code = _code(value)
        return code if code in _KNOWN_CHECKS else value
    return None


def _safe_metadata(value):
    # Project only provenance fields selected by the caller. Strip auth fields
    # even when they are nested inside an otherwise valid source or scope.
    if isinstance(value, Mapping):
        return {key: _safe_metadata(item) for key, item in value.items()
                if isinstance(key, str) and not _SECRET_FIELD.fullmatch(key) and not _CREDENTIAL.search(key)}
    if isinstance(value, (list, tuple)):
        return [_safe_metadata(item) for item in value]
    if isinstance(value, str) and _CREDENTIAL.search(value):
        return "[redacted]"
    return value


def _verified(row):
    return row.get("verified") is True and bool(row.get("source")) and not row.get("conflicting")


def classify_failure(error):
    """Classify one independently identified error using structured, verified attribution."""
    code = _code(error.get("code"))
    check = _check_code(error.get("check_code"))
    status = _code(error.get("http_status"))
    message = error.get("message")
    excerpt = None
    truncated = False
    excerpt_reason = None
    if error.get("transport_envelope") is True:
        excerpt_reason = "Transport envelope withheld."
    elif isinstance(message, str):
        if _CREDENTIAL.search(message):
            excerpt_reason = "Diagnostic message withheld because it contains credentials."
        else:
            excerpt = message[:EXCERPT_LIMIT]
            truncated = len(message) > EXCERPT_LIMIT

    candidates = set()
    if _verified(error):
        if code in _KNOWN_CHECKS or check in _KNOWN_CHECKS or (
            error.get("native_quality_check") is True and (check or code)
        ):
            candidates.add(_RESEARCH)
        if code in _PLATFORM_CODES:
            candidates.add(_PLATFORM)
        if code in _TECHNICAL_CODES or status == "429":
            candidates.add(_TECHNICAL)
    conflicting_checks = code in _KNOWN_CHECKS and check is not None and code != check
    bucket = next(iter(candidates)) if len(candidates) == 1 and not conflicting_checks else _UNCLASSIFIED
    reasons = {
        _RESEARCH: "Verified native platform quality check.",
        _PLATFORM: "Verified platform permission or rule failure.",
        _TECHNICAL: "Verified technical or transport failure.",
        _UNCLASSIFIED: "Missing or conflicting structured attribution.",
    }
    row = {key: _safe_metadata(error.get(key)) for key in ("error_id", "source", "region", "alpha_id", "original_verdict")}
    row.update(bucket=bucket, code=code or check or status, reason=reasons[bucket],
               original_excerpt=excerpt, truncated=truncated, excerpt_reason=excerpt_reason,
               warning=UNCLASSIFIED_WARNING if bucket == _UNCLASSIFIED else None)
    return row


def _fact_evidence(row, check_code):
    result_id = _safe_metadata(row.get("result_id"))
    if not check_code or not _verified(row) or type(result_id) not in (int, str) or result_id in ("", "[redacted]"):
        return None
    denominator = row.get("denominator")
    return {
        "result_id": result_id, "check_code": check_code, "known_check": check_code in _KNOWN_CHECKS,
        "denominator": denominator if type(denominator) is int and denominator > 0 else None,
        "source": _safe_metadata(row["source"]), "scope": _safe_metadata(row.get("scope")),
        "original_verdict": _safe_metadata(row.get("original_verdict")),
    }


def _fact_key(row):
    return json.dumps([row["check_code"], row["source"], row["scope"], row["original_verdict"]],
                      ensure_ascii=False, sort_keys=True)


def evaluate_failure_taxonomy(errors=(), *, check_results=()):
    """Report independent errors plus verified native check rows keyed by result_id.

    Supply errors separately when one notification has multiple identified causes.
    Each check row carries check_code, result_id, source, scope and original_verdict.
    A classified native error can also supply the check result's verified identity.
    """
    classified = []
    candidates = []
    for error in errors:
        record = classify_failure(error)
        classified.append(record)
        if record["bucket"] == _RESEARCH:
            candidates.append(_fact_evidence(error, _check_code(error.get("check_code")) or record["code"]))
    for check in check_results:
        if check.get("native_quality_check") is not False:
            candidates.append(_fact_evidence(check, _check_code(check.get("check_code"))))

    # Count the same native check at most once per resolved result identity.
    by_result = {}
    for row in candidates:
        if row is not None:
            by_result.setdefault((row["result_id"], row["check_code"]), []).append(row)

    facts = {}
    weak_codes = set()
    for rows in by_result.values():
        key = _fact_key(rows[0])
        if any(_fact_key(row) != key for row in rows[1:]):
            continue
        row = {field: value for field, value in rows[0].items() if field != "result_id"}
        fact = facts.setdefault(key, {**row, "count": 0, "denominators": set()})
        fact["count"] += 1
        fact["denominators"].update(item["denominator"] for item in rows if item["denominator"] is not None)
        if row["check_code"] in _INTERPRETATIONS and _code(row["original_verdict"]) in {"FAIL", "WARN", "WARNING"}:
            weak_codes.add(row["check_code"])

    fact_channel = []
    for fact in facts.values():
        denominators = fact.pop("denominators")
        fact["denominator"] = next(iter(denominators)) if len(denominators) == 1 else None
        fact_channel.append(fact)
    weak_channel = [{"check_code": code, "interpretation": _INTERPRETATIONS[code]} for code in sorted(weak_codes)]
    if _ASCII_DIGIT.search(json.dumps(weak_channel, ensure_ascii=False)):
        raise AssertionError("Weak-signal records must contain zero ASCII digits.")

    counts = Counter(record["bucket"] for record in classified)
    return {
        "summary": {"bucket_counts": {bucket: counts[bucket] for bucket in (_RESEARCH, _PLATFORM, _TECHNICAL, _UNCLASSIFIED)}},
        "payload": {"errors": classified, "fact_channel": fact_channel, "weak_signal_channel": weak_channel,
                    "rule_version": RULE_VERSION},
    }
