"""Read saved Memetic results and their provenance through one query path."""
import json
import math
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd
from wqb_sub.store import canonical_json as canonical

from .benchmark import digest as fingerprint
from .simulation_queue import (
    IDENTIFIER,
    MUTATIONS,
    PRUNING,
    RESEARCH_CANDIDATES,
    TIMED_OUT,
    payload_matches,
)
from .submission_store import VIETNAM, SubmissionStore

METRICS = ("sharpe", "fitness", "turnover")
TEMPLATE_COLUMNS = ("template_id", "template_version", "template_params", "field", "field_type", "adapter")
SOURCE_COLUMNS = ("search_mode", "source_datasets", "source_terms", "fallback_reason")
MUTATION_COLUMNS = ("parent_alpha_id", "parent_payload_key", "edit", "paired")
PRUNING_COLUMNS = ("dropped_term", "pruning_selected")
ROUND_COLUMNS = ("account_key", "profile", "run", "dataset", "search_mode", "source_datasets", "fallback_reason",
                 "alignment_dates", "at")
COLUMNS = ["account_key", "owner", "alpha_id", "expr", "profile", "run", "dataset", "kind", "status", "source", "ref",
           "phase", "group", "payload_key",
           "at", "checks", "settings", "notes", *METRICS, *TEMPLATE_COLUMNS, *SOURCE_COLUMNS, *MUTATION_COLUMNS,
           *PRUNING_COLUMNS]
LABELS = {
    "pass": "PASS đã ghi", "fail": "FAIL đã ghi", "error": "Lỗi",
    "check_fail": "FAIL kiểm tra", "check_none": "Chưa đủ kiểm tra",
    "unverified": "Chưa đủ bằng chứng", "pending": "Chờ kiểm tra BRAIN",
    "probe_saved": "Probe đã lưu", "simulation_saved": "Đã mô phỏng · chờ đánh giá",
    "verification_pending": "Chờ xác minh",
    TIMED_OUT: "Quá 10 phút chưa xác minh",
    "LATE_VERIFIED": "Kết quả xác minh đến muộn",
    "LATE_NATIVE_FAILED": "Lỗi BRAIN xác minh đến muộn",
    "PNL_TIMED_OUT": "Có Alpha ID · quá hạn PnL",
}
GROUPS = {"queued": "Trong hàng đợi", "sending": "Đang gửi", "polling": "Đang theo dõi BRAIN",
          "reconcile": "Cần đối soát", "complete": "Đã xử lý"}
MARKET_FIELDS = ("region", "delay", "universe", "neutralization")
TARGET_FIELDS = (*MARKET_FIELDS, "pyramid", "dataset")

def result_times(history):
    stamps = history["at"].astype("string")
    legacy_log = history["source"].isin({"Log ứng viên", "Kho term"}) & stamps.str.fullmatch(
        r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:\.\d+)?", na=False,
    )
    times = pd.to_datetime(stamps.mask(legacy_log), format="mixed", errors="coerce", utc=True)
    if legacy_log.any():
        # Older worker logs recorded Vietnam wall time without a UTC offset.
        local = pd.to_datetime(stamps[legacy_log], format="mixed", errors="coerce")
        times.loc[legacy_log] = local.dt.tz_localize(VIETNAM).dt.tz_convert("UTC")
    return times


def connect_readonly(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)


def read_json_lines(path, warnings):
    if not path.is_file():
        return
    try:
        with path.open(encoding="utf-8-sig") as stream:
            for number, line in enumerate(stream, 1):
                if line.strip():
                    try:
                        item = json.loads(line)
                        if isinstance(item, dict):
                            yield number, item
                    except ValueError:
                        warnings.append(f"{path.name} · dòng {number} chưa đọc được.")
    except (OSError, UnicodeError):
        warnings.append(f"Không đọc được {path.parent.name}/{path.name}.")


def read_object(path, warnings):
    try:
        item = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(item, dict):
            return item
    except (OSError, UnicodeError, ValueError):
        pass
    warnings.append(f"Không đọc được {path.parent.name}/{path.name}.")
    return {}


def saved_checks(checks, failures=()):
    if isinstance(checks, dict):
        items = {}
        for name, value in checks.items():
            if isinstance(value, (list, tuple)) and value:
                items[name] = {"result": value[0], "value": value[1] if len(value) > 1 else None}
            elif isinstance(value, dict):
                items[name] = value
            elif isinstance(value, str):
                items[name] = {"result": value}
    elif isinstance(checks, list):
        items = {row["name"]: row for row in checks if isinstance(row, dict) and row.get("name")}
    else:
        items = {}
    for reason in failures if isinstance(failures, list) else []:
        match = re.match(r"^([A-Z][A-Z0-9_]+)(?:[( :]|$)", str(reason))
        if match:
            items.setdefault(match[1], {"result": "FAIL"})
    return items


def from_native(alpha, alpha_id, profile, phase, ref):
    run, _, stage = phase.rpartition(":")
    metrics = alpha.get("is") or {}
    return dict(alpha_id=alpha_id, expr=(alpha.get("regular") or {}).get("code"),
                profile=profile, run=run, phase=stage,
                kind={"terms": "Probe", "candidates": "Ứng viên", RESEARCH_CANDIDATES: "Ứng viên",
                      MUTATIONS: "Mutation", PRUNING: "Rút term"}.get(stage, stage),
                status="simulation_saved" if alpha else "verification_pending",
                at=alpha.get("dateCreated"), checks=saved_checks(metrics.get("checks")),
                settings=alpha.get("settings"), source="SQLite", ref=ref,
                coverage=metrics.get("coverage"),
                **{key: metrics.get(key) for key in METRICS})


def read_queue(path):
    rows, groups, verified = [], [], []
    account_key = path.stem.removeprefix("simulation_")
    with closing(connect_readonly(path)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN")
        child_columns = {row[1] for row in connection.execute("PRAGMA table_info(children)")}
        order = "observed, rowid" if "observed" in child_columns else "rowid"
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        pnl_timeouts = set(map(tuple, connection.execute(
            "SELECT profile,phase,fingerprint,alpha_id FROM term_pnl_reads WHERE state='PNL_TIMED_OUT'"
        ))) if "term_pnl_reads" in tables else set()
        for group in connection.execute("SELECT id, profile, phase, status, note, payloads FROM groups"):
            raw_payloads = json.loads(group["payloads"])
            if any(isinstance(p, dict) and p.get("type") == "SUPER" for p in raw_payloads):
                continue
            run, _, stage = group["phase"].rpartition(":")
            children = connection.execute(
                f"SELECT alpha_id, fingerprint, result, failed FROM children WHERE group_id=? ORDER BY {order}",
                (group["id"],),
            ).fetchall()
            lifecycle = connection.execute(
                "SELECT cutoff_at,remote_state FROM simulation_deadlines WHERE group_id=?", (group["id"],)
            ).fetchone() if "simulation_deadlines" in tables else None
            detached = lifecycle is not None and lifecycle["cutoff_at"] is not None
            if detached:
                children = connection.execute(
                    "SELECT json_extract(result,'$.id') AS alpha_id,fingerprint,result,state='NATIVE_FAILED' AS failed "
                    "FROM simulation_outcomes WHERE group_id=? AND state<>'TIMED_OUT_UNVERIFIED'", (group["id"],),
                ).fetchall()
            groups.append({
                "account_key": account_key, "profile": group["profile"], "run": run, "stage": stage,
                "status": group["status"], "group": group["id"], "note": group["note"],
                "saved": sum(bool(child["result"]) for child in children),
                "failed": sum(bool(child["failed"]) for child in children),
                "detached": detached,
                "remote_state": lifecycle["remote_state"] if lifecycle else None,
            })
            payloads = {fingerprint(p): p for p in raw_payloads}
            groups[-1]["settings"] = {
                key: common_value(p.get("settings", {}).get(key) for p in payloads.values())
                for key in MARKET_FIELDS
            }
            ref = f"{path.name} · nhóm {group['id']}"
            if detached:
                rows.extend(timeout_rows(connection, group, payloads, account_key, ref, lifecycle["cutoff_at"]))
            for child in children:
                alpha_id = child["alpha_id"]
                if not alpha_id:
                    continue
                alpha = json.loads(child["result"]) if child["result"] else {}
                owner = alpha.get("author")
                record = from_native(alpha, alpha_id, group["profile"], group["phase"], ref)
                correct_owner = isinstance(owner, str) and fingerprint(owner)[:16] == account_key
                record.update(account_key=account_key, owner=owner if correct_owner else None, group=group["id"])
                payload_key = child["fingerprint"]
                payload = payloads.get(payload_key)
                if correct_owner and payload and payload_matches(payload, alpha, owner, alpha_id):
                    verified.append((account_key, payload_key, alpha_id, canonical(payload), ref))
                    record["payload_key"] = payload_key
                    if (group["profile"], group["phase"], payload_key, alpha_id) in pnl_timeouts:
                        record["status"] = "PNL_TIMED_OUT"
                elif alpha:
                    record.update(status="verification_pending", sharpe=None, fitness=None,
                                  turnover=None, checks={}, settings=None, owner=None)
                rows.append(record)
        if "phases" in tables:
            for phase in connection.execute("SELECT profile,phase,reused FROM phases WHERE reused <> '{}'"):
                if phase["phase"].rpartition(":")[2].startswith("super_"):
                    continue
                for payload_key, alpha in json.loads(phase["reused"]).items():
                    if isinstance(alpha, dict) and alpha.get("type") == "SUPER":
                        continue
                    owner, alpha_id = alpha.get("author"), alpha.get("id")
                    if (isinstance(alpha_id, str) and isinstance(owner, str)
                            and fingerprint(owner)[:16] == account_key):
                        record = from_native(alpha, alpha_id, phase["profile"], phase["phase"],
                                             f"{path.name} · tái dùng")
                        if (phase["profile"], phase["phase"], payload_key, alpha_id) in pnl_timeouts:
                            record["status"] = "PNL_TIMED_OUT"
                        rows.append(dict(record, account_key=account_key, owner=owner, payload_key=payload_key))
    return rows, groups, verified


def timeout_rows(connection, group, payloads, account_key, ref, cutoff):
    key, profile, phase = group["id"], group["profile"], group["phase"]
    for (fp,) in connection.execute(
        "SELECT fingerprint FROM simulation_outcomes WHERE group_id=? AND state=?", (key, TIMED_OUT),
    ):
        payload = payloads.get(fp)
        if payload is None:
            continue
        original = from_native({}, None, profile, phase, ref)
        original.update(account_key=account_key, group=key, payload_key=fp, status=TIMED_OUT,
                        source="Hạn mô phỏng", at=pd.Timestamp(cutoff, unit="s", tz="UTC").isoformat(),
                        expr=payload["regular"], settings=payload["settings"])
        yield original
        matches = connection.execute(
            "SELECT * FROM simulation_late_children WHERE group_id=? AND fingerprint=? "
            "AND (result IS NOT NULL OR failed!=0)", (key, fp),
        ).fetchall()
        if len(matches) != 1:
            continue
        match = matches[0]
        late = dict(original, source="Đối soát muộn",
                    at=pd.Timestamp(match["observed"], unit="s", tz="UTC").isoformat())
        if match["failed"]:
            yield dict(late, status="LATE_NATIVE_FAILED")
        elif match["result"]:
            alpha = json.loads(match["result"])
            owner, aid = alpha.get("author"), match["alpha_id"]
            if isinstance(owner, str) and fingerprint(owner)[:16] == account_key and (
                payload_matches(payload, alpha, owner, aid)
            ):
                yield dict(late, alpha_id=aid, status="LATE_VERIFIED")




def common_value(values):
    known = {value for value in values if isinstance(value, (str, int, float)) and pd.notna(value)}
    return next(iter(known)) if len(known) == 1 else None

def cached_targets(root, contexts, warnings):
    targets = {}
    for path in root.glob("*/fields_*.json"):
        key = (path.parent.name, path.stem.removeprefix("fields_"))
        if key not in contexts:
            continue
        try:
            rows = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(rows, list):
                raise TypeError("Invalid field catalog")
        except (OSError, UnicodeError, ValueError, TypeError):
            warnings.append(f"Không đọc được metadata target ở {path.parent.name}/{path.name}.")
            continue
        fields = [row for row in rows if isinstance(row, dict)]
        target = {key: common_value(row.get(key) for row in fields) for key in MARKET_FIELDS}
        multipliers = pd.to_numeric(pd.Series([row.get("pyramidMultiplier") for row in fields],
                                               dtype="object"), errors="coerce")
        target["pyramid"] = common_value(multipliers.tolist())
        targets[key] = target
    return targets


def add_target_columns(history, queue, root, warnings):
    contexts = set(zip(history["profile"], history["dataset"])) | set(zip(queue["profile"], queue["dataset"]))
    cached = cached_targets(root, contexts, warnings)
    by_identity = defaultdict(list)
    settings_rows = history[["account_key", "profile", "alpha_id", "settings"]]
    for account, profile, alpha_id, settings in settings_rows.itertuples(index=False, name=None):
        if isinstance(settings, dict) and settings:
            by_identity[account, profile, alpha_id].append(settings)
    by_alpha = {
        identity: {field: common_value(settings.get(field) for settings in values) for field in MARKET_FIELDS}
        for identity, values in by_identity.items()
    }
    for frame in (history, queue):
        values = []
        columns = ["account_key", "profile", "dataset", "settings"]
        if "alpha_id" in frame:
            columns.append("alpha_id")
        for row in frame[columns].itertuples(index=False):
            settings = row.settings if isinstance(row.settings, dict) else {}
            matched = by_alpha.get((row.account_key, row.profile, getattr(row, "alpha_id", None)), {})
            field_target = cached.get((row.profile, row.dataset), {})
            market = {key: settings.get(key) if settings.get(key) is not None else matched.get(key)
                      for key in MARKET_FIELDS}
            compatible = all(market[key] is None or field_target.get(key) is None
                             or market[key] == field_target[key] for key in MARKET_FIELDS)
            if compatible:
                for key in MARKET_FIELDS:
                    if market[key] is None:
                        market[key] = field_target.get(key)
            market["pyramid"] = field_target.get("pyramid") if compatible else None
            values.append(market)
        targets = pd.DataFrame(values, columns=[*MARKET_FIELDS, "pyramid"], index=frame.index)
        for key in targets:
            frame[key] = targets[key]
        frame["delay"] = pd.to_numeric(frame["delay"], errors="coerce").astype("Int64")
    return history, queue

def load_history(root):
    rows, groups, warnings, verified, rounds = [], [], [], [], []
    datasets, verdicts, terms = {}, {}, {}
    scope = {}
    pruning_winners = set()
    probe_templates = {}
    verified_probe_keys = set()
    for folder in sorted(path for path in root.glob("*") if path.is_dir() and path.resolve().is_relative_to(root.resolve())):
        profile = folder.name
        pending = folder / "round_pending.json"
        if pending.is_file():
            item = read_object(pending, warnings)
            if item.get("id"):
                datasets[profile, item["id"]] = item.get("dataset")
        for path in sorted(folder.glob("probe_templates_*.json")):
            for item in read_object(path, warnings).values():
                if isinstance(item, dict):
                    probe_templates[profile, item.get("run_id"), item.get("payload_key")] = item
        for _, item in read_json_lines(folder / "rounds.jsonl", warnings):
            if item.get("run_id"):
                datasets[profile, item["run_id"]] = item.get("dataset")
                pruning = item.get("pruning")
                if isinstance(pruning, dict) and isinstance(pruning.get("selected_alpha_id"), str):
                    pruning_winners.add((profile, item["run_id"], pruning["selected_alpha_id"]))
            if item.get("search_mode"):
                rounds.append({**item, "profile": profile, "run": item.get("run_id")})
        for line, item in read_json_lines(folder / "sims.jsonl", warnings):
            alpha_id, run = item.get("alpha_id"), item.get("run_id")
            if not alpha_id:
                continue
            checks = saved_checks(item.get("checks"), item.get("fails"))
            record = dict(alpha_id=alpha_id, profile=profile, run=run, dataset=item.get("dataset"),
                          at=item.get("at"), expr=item.get("expr"),
                          kind={"mutation": "Mutation", PRUNING: "Rút term"}.get(item.get("role"), "Ứng viên"),
                          phase=item.get("phase"), status=item.get("verdict"), checks=checks,
                          notes=item.get("fails") or item.get("error"),
                          source="Log ứng viên", ref=f"{profile}/sims.jsonl · dòng {line}",
                          payload_key=item.get("payload_key"),
                          **{key: item.get(key) for key in (*METRICS, *SOURCE_COLUMNS, *MUTATION_COLUMNS,
                                                            "dropped_term")})
            rows.append(record)
            if run:
                datasets.setdefault((profile, run), record["dataset"])
                verdicts[profile, run, alpha_id, record["kind"]] = record
        for path in sorted(folder.glob("terms_*.json")):
            for expr, item in read_object(path, warnings).items():
                if not isinstance(item, dict) or not item.get("alpha_id"):
                    continue
                dataset = item.get("dataset") or path.stem.removeprefix("terms_")
                terms[profile, item["alpha_id"]] = dataset
                rows.append(dict(alpha_id=item["alpha_id"], profile=profile, dataset=dataset, at=item.get("at"),
                                 expr=expr, kind="Probe", phase="terms",
                                 status=item.get("pnl_state") if item.get("pnl_state") == "PNL_TIMED_OUT" else "probe_saved",
                                 checks={}, source="Kho term",
                                 ref=f"{profile}/{path.name}",
                                 payload_key=item.get("payload_key"), run=item.get("run_id") if item.get("template_id") else None,
                                 **{key: item.get(key) for key in (*METRICS, *TEMPLATE_COLUMNS)}))

    for path in sorted(root.glob("simulation_*.sqlite")):
        if not path.resolve().is_relative_to(root.resolve()):
            continue
        try:
            native_rows, native_groups, exact = read_queue(path)
        except (OSError, sqlite3.Error, ValueError) as error:
            warnings.append(f"Tạm thời không đọc được {path.name} ({type(error).__name__}).")
            continue
        groups.extend(native_groups)
        verified.extend(exact)
        for row in native_rows:
            profile, run, alpha_id = row["profile"], row["run"], row["alpha_id"]
            row["dataset"] = datasets.get((profile, run)) or terms.get((profile, alpha_id))
            item = probe_templates.get((profile, run, row.get("payload_key")))
            if (row["kind"] == "Probe" and item and row.get("payload_key") and
                    item.get("account_key") == row["account_key"] and item.get("alpha_id") == alpha_id
                    and item.get("expr") == row["expr"]):
                row.update({key: item.get(key) for key in TEMPLATE_COLUMNS})
                row["dataset"] = item.get("dataset") or row["dataset"]
                verified_probe_keys.add((profile, run, row["payload_key"], alpha_id))
            verdict = verdicts.get((profile, run, alpha_id, row["kind"]))
            if (verdict and row["status"] == "simulation_saved"
                    and (not verdict["payload_key"] or (
                        verdict["payload_key"] == row.get("payload_key") and verdict["expr"] == row["expr"]
                    ))):
                scope.setdefault((profile, run, alpha_id, row["kind"]), set()).add((row["account_key"], row["owner"]))
                row["status"] = verdict["status"]
                row["checks"] = {**row["checks"], **verdict["checks"]}
                row.update({key: verdict[key] for key in (*SOURCE_COLUMNS, *MUTATION_COLUMNS, "dropped_term")})
            rows.append(row)

    for row in rows:
        identity = (row["profile"], row.get("run"), row["alpha_id"], row["kind"])
        if row["kind"] in {"Ứng viên", "Rút term"} and identity[:3] in pruning_winners:
            row["pruning_selected"] = True
        matches = scope.get(identity, ())
        if row["source"] == "Log ứng viên" and len(matches) == 1:
            row["account_key"], row["owner"] = next(iter(matches))
    history = pd.DataFrame([
        row for row in rows if row["source"] != "Kho term" or
        (row["profile"], row.get("run"), row.get("payload_key"), row["alpha_id"]) not in verified_probe_keys
    ], columns=COLUMNS)
    history["account_key"] = history["account_key"].astype("string").fillna("")
    history["time"] = result_times(history)
    history["priority"] = history["source"].map({"Log ứng viên": 0, "SQLite": 1, "Kho term": 2,
                                                "Hạn mô phỏng": 1, "Đối soát muộn": 1})
    history.loc[history["status"].eq("verification_pending"), "priority"] = 3
    for metric in METRICS:
        history[metric] = pd.to_numeric(history[metric], errors="coerce")
    queue = pd.DataFrame(groups, columns=["account_key", "profile", "run", "stage", "status", "group", "note",
                                          "saved", "failed", "settings", "detached", "remote_state"])
    queue["dataset"] = [datasets.get((row.profile, row.run)) for row in queue.itertuples()]
    history, queue = add_target_columns(history, queue, root, warnings)
    return history, queue, verified, warnings, pd.DataFrame(rounds, columns=ROUND_COLUMNS)

def contains(series, value):
    return series.fillna("").astype(str).str.contains(value, case=False, regex=False)


def source_datasets(value):
    return tuple(item for item in value if isinstance(item, str)) if isinstance(value, (list, tuple)) else ()


def search_history(history, query="", profile="", run="", dataset="", status="", gate="", gate_result="", phase="",
                   ranges=None):
    selected = history
    for column, value in (("profile", profile), ("status", status), ("phase", phase)):
        if value:
            selected = selected[selected[column].eq(value)]
    if run:
        selected = selected[contains(selected["run"], run)]
    if dataset:
        sources = selected["source_datasets"].map(
            lambda value: any(dataset.casefold() in item.casefold() for item in source_datasets(value))
        )
        selected = selected[contains(selected["dataset"], dataset) | sources]
    if query:
        selected = selected[contains(selected["alpha_id"], query) | contains(selected["expr"], query)
                            | contains(selected["group"], query) | contains(selected["payload_key"], query)]
    if gate or gate_result:
        def matches_gate(checks):
            return any((not gate or name == gate) and
                       (not gate_result or str(value.get("result")).upper() == gate_result)
                       for name, value in checks.items())
        selected = selected[selected["checks"].map(matches_gate).astype(bool)]
    for key, (minimum, maximum) in (ranges or {}).items():
        values = selected[key].mul(100) if key == "turnover" else selected[key]
        if minimum is not None:
            selected = selected[values.ge(minimum)]
            values = values.loc[selected.index]
        if maximum is not None:
            selected = selected[values.le(maximum)]
    return selected


def unique_rows(matches):
    attempts = matches["status"].isin({TIMED_OUT, "LATE_VERIFIED", "LATE_NATIVE_FAILED"})
    other = matches[~attempts]
    variant_round = other["run"].where(other["kind"].isin({"Mutation", "Rút term"}), "").fillna("")
    alphas = (other.assign(_variant_round=variant_round)
              .sort_values(["priority", "time"], ascending=[True, False])
              .drop_duplicates(["account_key", "alpha_id", "_variant_round"]).drop(columns="_variant_round"))
    return pd.concat([alphas, matches[attempts]]).sort_values("time", ascending=False)


def result_table(rows):
    result = rows[["alpha_id", "account_key", "kind", "status", "submission", "region", "delay", "universe", "dataset", *METRICS, "profile", "run", "expr"]].copy()
    result["account_key"] = result["account_key"].str.slice(0, 8).replace("", "Chưa rõ")
    result["submission"] = result["submission"].map(lambda value: SUBMIT_LABELS.get(value, value))
    result["status"] = result["status"].map(lambda value: LABELS.get(value, value))
    result["turnover"] = result["turnover"].mul(100).round(2)
    result[["sharpe", "fitness"]] = result[["sharpe", "fitness"]].round(3)
    result["expr"] = result["expr"].fillna("").str.slice(0, 88)
    if rows["status"].isin({TIMED_OUT, "LATE_VERIFIED", "LATE_NATIVE_FAILED"}).any():
        result["Pha"] = rows["phase"].fillna("")
        result["Nhóm"] = rows["group"].fillna("").str.slice(0, 12)
        result["Mã payload"] = rows["payload_key"].fillna("").str.slice(0, 12)
    if "template_id" in rows and rows["template_id"].notna().any():
        result["Mẫu"] = rows["template_id"].fillna("")
        result["Field"] = rows["field"].fillna("")
        result["Tham số"] = rows["template_params"].map(
            lambda params: ", ".join(f"{name}={value}" for name, value in params.items())
            if isinstance(params, dict) else ""
        )
    if "search_mode" in rows and rows["search_mode"].notna().any():
        result["Nguồn term"] = rows["source_datasets"].map(lambda value: ", ".join(source_datasets(value)))
        result["Cách ghép"] = rows["search_mode"].map({"mixed": "Ghép dataset", "fallback": "Một dataset"})
        result["Lý do về một nguồn"] = rows["fallback_reason"].fillna("")
    if "parent_alpha_id" in rows and rows["parent_alpha_id"].notna().any():
        result["Alpha cha"] = rows["parent_alpha_id"].fillna("")
    if "edit" in rows and rows["edit"].notna().any():
        result["Mutation"] = rows["edit"].map(lambda edit: edit.get("kind", "") if isinstance(edit, dict) else "")
    if "dropped_term" in rows and rows["dropped_term"].notna().any():
        result["Term đã bỏ"] = rows["dropped_term"].map(
            lambda term: f"{'−' if term[1] == -1 else '+'} {term[0]}"
            if isinstance(term, list) and len(term) == 2 else ""
        )
    if "pruning_selected" in rows:
        chosen = rows["pruning_selected"].eq(True)
        if chosen.any() or rows["kind"].eq("Rút term").any():
            result["Chọn theo Prod Corr"] = chosen.map({True: "Đã chọn", False: ""})
            correlations = rows["checks"].map(
                lambda checks: (checks.get("PROD_CORRELATION") or {}).get("value") if isinstance(checks, dict) else None
            )
            result["Prod Corr BRAIN"] = pd.to_numeric(correlations, errors="coerce").round(4)
    return result.rename(columns={
        "alpha_id": "Alpha ID", "account_key": "Tài khoản", "submission": "Submit", "kind": "Loại", "status": "Trạng thái", "dataset": "Dataset",
        "region": "Region", "delay": "Delay", "universe": "Universe",
        "sharpe": "Sharpe", "fitness": "Fitness", "turnover": "TO (%)",
        "profile": "Profile", "run": "Mã vòng", "expr": "Công thức",
    }).astype(object).fillna("").reset_index(drop=True)


@dataclass
class Results:
    rows: pd.DataFrame
    groups: pd.DataFrame
    verified: list
    warnings: list
    rounds: pd.DataFrame = field(default_factory=lambda: pd.DataFrame(columns=ROUND_COLUMNS))


@dataclass(frozen=True)
class SavedRun:
    account_key: str
    profile: str
    worker_ids: tuple[str, ...]
    run_id: str | None = None
    account: str | None = field(default=None, repr=False)
    status: str | None = None
    completed: int | None = None
    total: int | None = None

    @property
    def label(self):
        identity = self.run_id or (self.worker_ids[0] if self.worker_ids else "legacy")
        scope = self.account_key[:8] if self.account_key else "Chưa rõ tài khoản"
        progress = f" · {self.completed}/{self.total} vòng" if self.total else ""
        return f"{scope} · {self.profile or 'Telegram'} · {identity[:12]}{progress}"


SUBMIT_LABELS = {
    "CONFIRMED": "Đã submit", "RECONCILE": "Chờ đối soát", "SUBMITTABLE": "Submittable",
    "INELIGIBLE": "Chưa đủ điều kiện", "REJECTED": "BRAIN từ chối",
    "NOT_REVIEWED": "Chưa rà soát", "UNKNOWN": "Chưa rõ",
}


def load_results(root):
    """Read saved evidence without a BRAIN session or a write-capable database."""
    rows, groups, verified, warnings, rounds = load_history(root)
    rows["submission"] = "UNKNOWN"
    rows["submit_evidence"] = [{} for _ in rows.index]
    ledger = SubmissionStore(root, read_only=True)
    if ledger.path.is_file():
        for owner, owner_rows in rows[rows["owner"].notna()].groupby("owner"):
            try:
                projection = ledger.projection(owner)
            except (OSError, sqlite3.Error, ValueError):
                warnings.append("Chưa đọc được sổ Submit cho một tài khoản.")
                continue
            evidence = owner_rows["alpha_id"].map(lambda alpha_id: projection.get(alpha_id, {}))
            rows.loc[evidence.index, "submission"] = evidence.map(
                lambda record: record.get("state", "NOT_REVIEWED")
            )
            rows.loc[evidence.index, "submit_evidence"] = evidence
    return Results(rows.drop(columns=["owner"]), groups, verified, warnings, rounds)


def saved_runs(root, data):
    """List Telegram runs and local rounds. Preserve their distinct ID namespaces."""
    result = []
    known = set()
    store = root / "telegram_runs.sqlite"
    if store.is_file():
        try:
            with closing(connect_readonly(store)) as db:
                db.execute("BEGIN")
                runs = db.execute("SELECT id,account,manifest,status,completed FROM runs "
                                  "WHERE account NOT LIKE 'telegram-test/%' ORDER BY created DESC")
                for key, account, manifest, status, completed in runs:
                    round_ids = tuple(row[0] for row in db.execute(
                        "SELECT worker_id FROM rounds WHERE run_id=? ORDER BY ordinal", (key,)))
                    account_key = fingerprint(account)[:16]
                    matching = data.groups[data.groups["account_key"].eq(account_key)
                                           & data.groups["run"].isin(round_ids)]
                    profile = common_value(matching["profile"]) or ""
                    known.update((account_key, round_id) for round_id in round_ids)
                    result.append(SavedRun(account_key, profile, round_ids, key, account, status,
                                           completed, json.loads(manifest)["settings"]["rounds"]))
        except (OSError, sqlite3.Error, KeyError, TypeError, ValueError):
            data.warnings.append("Chưa đọc được đầy đủ danh sách ca Telegram.")
    local = pd.concat([frame[["account_key", "profile", "run"]] for frame in (data.groups, data.rows, data.rounds)])
    local = local.fillna("").drop_duplicates()
    for row in local.itertuples(index=False):
        if (row.account_key, row.run) not in known:
            result.append(SavedRun(row.account_key, row.profile, (row.run,) if row.run else ()))
    return result


def select_run(rows, run, worker_id=None):
    if worker_id is not None and worker_id not in run.worker_ids:
        raise ValueError("Vòng không thuộc ca đã chọn.")
    scope = rows["account_key"].eq(run.account_key)
    if run.profile:
        scope &= rows["profile"].eq(run.profile)
    if worker_id is not None:
        return rows[scope & rows["run"].eq(worker_id)]
    if run.worker_ids:
        return rows[scope & rows["run"].isin(run.worker_ids)]
    if run.run_id:
        return rows.iloc[0:0]
    return rows[scope & rows["run"].fillna("").eq("")]


def parse_range(text):
    if not text.strip():
        return None
    parts = text.split(":")
    if len(parts) > 2:
        raise ValueError("Nhập khoảng theo dạng min:max.")
    numbers = [float(part.strip().replace(",", ".")) if part.strip() else None for part in parts]
    lower, upper = (numbers[0], None) if len(numbers) == 1 else numbers
    if (any(value is not None and not math.isfinite(value) for value in (lower, upper))
            or (lower is not None and upper is not None and lower > upper)):
        raise ValueError("Giới hạn số không hợp lệ.")
    return lower, upper


def filter_scope(rows, *, account=None, target=None):
    if account is not None:
        rows = rows[rows["account_key"].eq(account)]
    for name, value in (target or {}).items():
        if name not in TARGET_FIELDS:
            raise ValueError(f"Bộ lọc target không hỗ trợ: {name}")
        if value is not None and value != "":
            if name == "delay":
                value = int(str(value).upper().removeprefix("D"))
            elif name == "pyramid":
                value = float(value)
            matches = rows[name].eq(value)
            if name == "dataset" and "source_datasets" in rows:
                matches |= rows["source_datasets"].map(lambda sources: value in source_datasets(sources)).astype(bool)
            rows = rows[matches]
    return rows


def filter_results(rows, *, account=None, target=None, submission="", **criteria):
    rows = filter_scope(rows, account=account, target=target)
    if submission:
        rows = rows[rows["submission"].eq(submission)]
    return search_history(rows, **criteria)


def saved_pnl(root, alpha_id, rows):
    if not isinstance(alpha_id, str) or not IDENTIFIER.fullmatch(alpha_id):
        return None
    for profile in rows.loc[rows["alpha_id"].eq(alpha_id), "profile"].dropna().unique():
        if not isinstance(profile, str) or Path(profile).name != profile or profile in {".", ".."}:
            continue
        path = root / profile / f"pnl_{alpha_id}.npy"
        try:
            if not path.resolve().is_relative_to(root.resolve()) or not path.is_file():
                continue
            values = np.load(path, allow_pickle=False)
            if isinstance(values, np.ndarray) and values.ndim == 2 and values.shape[0] == 2:
                return pd.DataFrame({"Ngày": values[0], "PnL": pd.to_numeric(values[1], errors="coerce")})
        except (OSError, EOFError, ValueError):
            continue
    return None


# The Katyusha projection is payload-based. The notebook's display table can contain
# several log records per simulation and cannot prove ownership by its short key.
def _local_date(value):
    from datetime import datetime
    if isinstance(value,(int,float)):
        return datetime.fromtimestamp(value,VIETNAM).isoformat()
    try:
        stamp = datetime.fromisoformat(value)
        return (stamp.astimezone(VIETNAM) if stamp.tzinfo else stamp.replace(tzinfo=VIETNAM)).isoformat()
    except (TypeError,ValueError):
        return ""


def _regular_workers(path, account):
    import hashlib
    if not path.is_file():
        return {}
    workers = {}
    with closing(connect_readonly(path)) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        linked = "katyusha_runs" in tables
        join = " LEFT JOIN katyusha_runs k ON k.run_id=u.id " if linked else ""
        link = "k.owner,k.config_digest,k.origin,k.schema_version" if linked else "NULL,NULL,NULL,NULL"
        profiles = dict(db.execute("SELECT run_id,profile FROM katyusha_profiles")) if "katyusha_profiles" in tables else {}
        for wid,ds,rid,owner,raw,seal,controller,binding,origin,version in db.execute(
                "SELECT r.worker_id,r.dataset,u.id,u.account,u.manifest,u.digest,"+link+
                " FROM rounds r JOIN runs u ON u.id=r.run_id"+join):
            workers[wid] = None  # known foreign or unverifiable worker cannot fall back to legacy mode
            if owner != account or hashlib.sha256(raw.encode()).hexdigest()!=seal:
                continue
            if controller is not None and (controller != owner or binding != seal or version != 1):
                continue
            manifest=json.loads(raw)
            if manifest.get("run_kind","regular") != "regular":
                continue
            conf=manifest["settings"]
            workers[wid]=dict(run_id=rid, dataset=ds, method=conf.get("combination_mode","legacy"),
                              origin=origin or "grand_order", profile=profiles.get(rid),
                              require_pyramid_check=conf.get("require_pyramid_check",False))
    return workers


def _regular_payloads(path, *, terms_only=False):
    from .simulation_queue import ROUND_STAGES
    if not path.is_file():
        return
    with closing(connect_readonly(path)) as db:
        db.row_factory=sqlite3.Row
        db.execute("BEGIN")
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for g in db.execute("SELECT * FROM groups"):
            if terms_only and not g["phase"].endswith(":terms"):
                continue
            if g["phase"].rpartition(":")[2] not in ROUND_STAGES:
                continue
            gid=g["id"]
            results=defaultdict(list)
            for child in db.execute("SELECT fingerprint,result,failed,alpha_id FROM children WHERE group_id=?",(gid,)):
                results[child[0]].append((child[1],child[2],child[3]))
            frozen={}
            if "simulation_outcomes" in tables:
                frozen={r[0]:r for r in db.execute("SELECT fingerprint,state,result FROM simulation_outcomes "
                                                    "WHERE group_id=?",(gid,))}
            for p in json.loads(g["payloads"]):
                if p.get("type")!="REGULAR":
                    continue
                fp=fingerprint(p)
                entries=results.get(fp,[])
                body,failed,aid=entries[0] if len(entries)==1 else (None,False,None)
                late=timeout=False
                if fp in frozen:
                    _,state,body=frozen[fp]
                    timeout,failed,aid=state==TIMED_OUT,state=="NATIVE_FAILED",None
                    if timeout and "simulation_late_children" in tables:
                        found=db.execute("SELECT result,failed,alpha_id FROM simulation_late_children "
                                         "WHERE group_id=? AND fingerprint=? AND (result IS NOT NULL OR failed!=0)",
                                         (gid,fp)).fetchall()
                        if len(found)==1:
                            body,failed,aid=found[0]
                            late=True
                reason=TIMED_OUT if timeout else "NATIVE_FAILED" if failed else g["status"] if not body else None
                yield (g["profile"],g["phase"],gid,p,fp,json.loads(body) if body else None,aid,
                       g["accepted"] or g["created"],reason,late)
        if "phases" in tables:
            for plan in db.execute("SELECT * FROM phases WHERE reused<>'{}'"):
                if terms_only and not plan["phase"].endswith(":terms"):
                    continue
                if plan["phase"].rpartition(":")[2] not in ROUND_STAGES:
                    continue
                by_key={fingerprint(p):p for p in json.loads(plan["manifest"])[1]}
                for fp,alpha in json.loads(plan["reused"]).items():
                    p=by_key.get(fp)
                    if p and p.get("type")=="REGULAR":
                        yield plan["profile"],plan["phase"],None,p,fp,alpha,None,None,None,False


def _source_logs(folder, account, *, terms_only=False):
    index,terms,winners={},{},{}
    def local(file):
        return file.is_file() and file.resolve().is_relative_to(folder.resolve())
    def owned(row):
        return (row.get("account") in (None,account) and row.get("account_key") in (None,fingerprint(account)[:16])
                and row.get("profile") in (None,folder.name) and row.get("type","REGULAR")=="REGULAR")
    for filename in (() if terms_only else ("sims.jsonl","rounds.jsonl")):
        file=folder/filename
        if not local(file):
            continue
        for _,row in read_json_lines(file,[]):
            if not owned(row):
                continue
            if filename=="rounds.jsonl":
                winners[row.get("run_id")]=(row.get("pruning") or {}).get("selected_alpha_id")
            else:
                index[row.get("run_id"),row.get("alpha_id"),row.get("expr"),row.get("decay")]=row
                if row.get("payload_key"):
                    index[row.get("run_id"),row.get("alpha_id"),row["payload_key"]]=row
    for file in folder.glob("terms_*.json"):
        if local(file):
            for expr,item in read_object(file,[]).items():
                if isinstance(item,dict) and owned(item):
                    terms[expr]={k:item[k] for k in ("field","field_type","window","dataset","alpha_id") if k in item}
                    terms[expr].setdefault("dataset",file.stem[6:])
    return index,terms,winners


def _project_regular(root, account, path, ledger, *, probe_scope=None):
    import hashlib
    from .katyusha_bridge.readonly import qualified
    from .qualification import finite
    from .simulation_queue import stage_name
    jobs=_regular_workers(root/"telegram_runs.sqlite",account)
    cache={}
    submissions=ledger.projection(account) if probe_scope is None else {}
    owner=hashlib.sha256(account.encode()).hexdigest()[:8]
    for profile,phase,gid,p,fp,alpha,native_id,at,reason,late in _regular_payloads(path, terms_only=probe_scope is not None):
        wid,_,stage=phase.rpartition(":")
        stage=stage_name(stage)
        job=jobs.get(wid,{})
        if job is None or not wid or job.get("profile") not in (None,profile) or not IDENTIFIER.fullmatch(profile):
            continue
        if probe_scope is not None and any(
            p["settings"].get("instrumentType" if name == "instrument" else name) != value
            for name, value in probe_scope.items()
        ):
            continue
        aid=(alpha or {}).get("id")
        if alpha is not None:
            if (not isinstance(aid,str) or not IDENTIFIER.fullmatch(aid) or native_id not in (None,aid)
                    or not payload_matches(p,alpha,account,aid)):
                continue
        elif not job or native_id:
            continue
        expr,settings=p["regular"],p["settings"]
        folder=root/profile
        if not folder.resolve().is_relative_to(root.resolve()):
            continue
        if profile not in cache:
            cache[profile]=_source_logs(folder,account,terms_only=probe_scope is not None)
        logs,terms,winners=cache[profile]
        log=logs.get((wid,aid,expr,settings.get("decay",0)),{}) if aid and not late else {}
        if stage==MUTATIONS and aid and not late:
            # Grand Order mutation records omit decay but bind the complete payload hash.
            log=logs.get((wid,aid,fp),{})
        if log.get("payload_key") not in (None,fp):
            log={}
        sources=[t for t in log.get("source_terms") or [] if isinstance(t,dict)]
        if not sources:
            pairs=log.get("terms") or ([(expr,1)] if stage=="terms" else [])
            sources=[dict(terms.get(pair[0],{}),term=pair[0],sign=pair[1]) for pair in pairs
                     if isinstance(pair,(list,tuple)) and len(pair)==2 and isinstance(pair[0],str)]
        primary=job.get("dataset") or log.get("dataset")
        datasets=list(dict.fromkeys(x for x in [primary,*(log.get("source_datasets") or []),
                      *(t.get("dataset") for t in sources)] if isinstance(x,str) and x))
        fields=[]
        for t in sources:
            ds=t.get("dataset") or primary
            field=t.get("field")
            if ds and field and [ds,field] not in fields:
                fields.append([ds,field])
        metrics=(alpha or {}).get("is") or {}
        checks={**saved_checks(metrics.get("checks")),**saved_checks(log.get("checks"))}
        if log.get("checks"):
            proof=dict(log,checks={k:[v.get("result"),v.get("value")] for k,v in checks.items()})
        else:
            proof={}
        recorded=qualified(proof,dict(settings,require_pyramid_check=job.get("require_pyramid_check",False)))
        submitted=submissions.get(aid,{}).get("state")=="CONFIRMED"
        moment=_local_date(log.get("at")) or _local_date((alpha or {}).get("dateCreated")) or _local_date(at)
        lineage={key:log.get(key) for key in (*MUTATION_COLUMNS,"dropped_term") if log.get(key) is not None}
        if winners.get(wid) and stage in ("candidates","pruning"):
            lineage["pruning_selected"]=aid==winners[wid]
        key=fingerprint([account,profile,wid,stage,fp])
        yield dict(key=key,owner=owner,run_id=job.get("run_id"),worker_id=wid,phase=stage,group_id=gid,
                   origin=job.get("origin","grand_order"),payload_key=fp,alpha_id=aid,profile=profile,
                   alpha_url=("https://platform.worldquantbrain.com/alpha/"+aid) if aid else None,
                   expression=expr,settings=settings,market={k:settings.get(k) for k in ("region","universe","delay")},
                   dataset=primary,sources=datasets,fields=fields,terms=sources,lineage=lineage,
                   method=job.get("method") or log.get("combination_mode") or "unknown",
                   H=log.get("H") if finite(log.get("H")) else None,estimates=log.get("pred") or log.get("research_prediction") or {},
                   measurements={k:metrics.get(k,log.get(k)) for k in METRICS},
                   checks=checks,pass_recorded=recorded,submitted=submitted,date=moment[:10],at=moment,
                   pending_reason=reason,late=late,reused=gid is None,verdict=log.get("verdict"),
                   notes=log["fails"] if isinstance(log.get("fails"),list) else [],fallback=log.get("fallback_reason"),
                   require_pyramid_check=job.get("require_pyramid_check",False))

def _add_mutation_sources(rows):
    parents={(r["worker_id"],r["alpha_id"],r["payload_key"]): r for r in rows
             if r["phase"]=="candidates" and r["alpha_id"] and not r["late"]}
    for row in rows:
        if row["phase"]!=MUTATIONS or row["terms"]:
            continue
        lineage=row["lineage"]
        parent=parents.get((row["worker_id"],lineage.get("parent_alpha_id"),lineage.get("parent_payload_key")))
        edit=lineage.get("edit")
        if not parent or not isinstance(edit,dict):
            continue
        terms=[dict(t) for t in parent["terms"]]
        if edit.get("kind")!="smooth":
            changed=[t for t in terms if t.get("term")==edit.get("original_term")]
            if len(changed)!=1 or not edit.get("mutated_term"):
                continue
            term=changed[0]
            term["term"]=edit["mutated_term"]
            term.pop("alpha_id",None)
            if edit["kind"]=="data":
                term.update(field=edit.get("after"),dataset=edit.get("dataset"))
            elif edit["kind"] in ("window","operator"):
                term[edit["kind"]]=edit.get("after")
        row["terms"]=terms
        row["fields"]=[list(p) for p in dict.fromkeys((t["dataset"],t["field"]) for t in terms
                                                      if t.get("dataset") and t.get("field"))]
        row["sources"]=list(dict.fromkeys(ds for ds,_ in row["fields"])) or row["sources"]


def _json_evidence(v):
    if isinstance(v,dict):
        return {k:_json_evidence(n) for k,n in v.items()}
    if isinstance(v,(tuple,list)):
        return [_json_evidence(n) for n in v]
    return None if isinstance(v,float) and not math.isfinite(v) else v


class RegularResults:
    """Account-bound read model. Never use a short account key as proof of ownership."""
    def __init__(self,root,account):
        from threading import RLock
        from .simulation_queue import account_path
        from .alpha_recheck import AlphaRecheck
        self.root,self.account=Path(root).resolve(),account
        self.path=account_path(self.root,account)
        self.ledger=SubmissionStore(self.root,read_only=True)
        self.job=AlphaRecheck(None,self.root,account)
        self.lock=RLock()
        self.version=None
        self.rows=[]
        self.base=[]

    def _signature(self):
        files=[self.path,self.root/"telegram_runs.sqlite",self.ledger.path]
        files.extend([Path(str(p)+suffix) for p in files for suffix in ("-wal","-journal")])
        for pattern in ("*/sims.jsonl","*/rounds.jsonl","*/terms_*.json"):
            files.extend(self.root.glob(pattern))
        stamps=[]
        for path in files:
            if not path.resolve().is_relative_to(self.root):
                raise PermissionError
            try:
                stat=path.stat()
                stamps.append((str(path),stat.st_mtime_ns,stat.st_size))
            except FileNotFoundError:
                continue
        return tuple(sorted(stamps))

    def _refresh(self):
        from .alpha_recheck import CORRELATIONS, correlation_only, has_correlation_value, has_failed_gate
        with self.lock:
            version=self._signature()
            observed=self.job.evidence()
            if version==self.version and self.observed==observed:
                return self.rows
            if version!=self.version:
                self.base=[_json_evidence(r) for r in _project_regular(self.root,self.account,self.path,self.ledger)]
                _add_mutation_sources(self.base)
            data={}
            for original in self.base:
                row=dict(original, checks=dict(original["checks"]))
                aid=row["alpha_id"]
                checks=row["checks"]
                outcome,new=observed.get(aid,(None,{}))
                for name,gate in new.items():
                    if (name in CORRELATIONS and has_correlation_value(checks.get(name,{}))
                            and not has_correlation_value(gate) and gate.get("result")!="FAIL"):
                        continue
                    checks[name]=gate
                row["recheck"]=outcome
                if row["require_pyramid_check"] and "MATCHES_PYRAMID" not in checks:
                    checks["MATCHES_PYRAMID"]={"result":"MISSING"}
                row["eligible"]=bool(aid and row["phase"] in ("candidates",MUTATIONS,PRUNING)
                   and not row["submitted"] and not row["pending_reason"] and not row["late"]
                   and correlation_only(checks,row["notes"]+(["MATCHES_PYRAMID"] if row["require_pyramid_check"] else [])))
                row["status"]=("late" if row["late"] else "failed" if has_failed_gate(checks)
                    or row["pending_reason"]=="NATIVE_FAILED" or row["verdict"]=="fail"
                    else "corr_only" if row["eligible"] else "pass" if row["pass_recorded"]
                    else "pending" if row["pending_reason"] or any(g.get("result")=="PENDING" for g in checks.values())
                    else "unverified")
                data[row["key"]]=row
            self.rows=sorted(data.values(),key=lambda r:(r["at"],r["key"]),reverse=True)
            self.version=version
            self.observed=observed
            return self.rows

    def matches(self,filters):
        from datetime import date
        if (not isinstance(filters,dict) or set(filters)-{"date_from","date_to","region","universe","dataset",
                "method","run_id","phase","status","q","profile","delay","worker_id"}
                or any(not isinstance(v,str) or len(v)>256 for v in filters.values())):
            raise ValueError
        for key in ("date_from","date_to"):
            if filters.get(key):
                date.fromisoformat(filters[key])
        if filters.get("date_to") and filters.get("date_from","")>filters["date_to"]:
            raise ValueError
        status=filters.get("status")
        if status and status not in {"submitted","pass","late","corr_only","pending","failed","unverified","timed_out","reused"}:
            raise ValueError
        for row in self._refresh():
            if any(filters.get(k) and filters[k]!=row[k] for k in ("method","run_id","phase","profile","worker_id")):
                continue
            if any(filters.get(k) and filters[k]!=str(row["market"][k]) for k in ("region","universe","delay")):
                continue
            if filters.get("dataset") and filters["dataset"] not in row["sources"]:
                continue
            if filters.get("date_from") and row["date"]<filters["date_from"]:
                continue
            if filters.get("date_to") and (not row["date"] or row["date"]>filters["date_to"]):
                continue
            if status and not {"pass":row["pass_recorded"],"submitted":row["submitted"],"corr_only":row["eligible"],
                               "timed_out":row["pending_reason"]==TIMED_OUT,"reused":row["reused"]}.get(status,row["status"]==status):
                continue
            if filters.get("q") and filters["q"].casefold() not in " ".join(
                    str(row[k] or "") for k in ("alpha_id","expression","key","run_id","worker_id")).casefold():
                continue
            yield row

    def page(self,filters,*,cursor=0,limit=25):
        if type(cursor) is not int or type(limit) is not int or cursor<0 or not 1<=limit<=100:
            raise ValueError
        rows=list(self.matches(filters))
        def count(column):
            return len({r[column] for r in rows if r[column]})
        return dict(items=rows[cursor:cursor+limit],total=len(rows),unique_ids=count("alpha_id"),runs=count("run_id"),
                    passed=len({r["alpha_id"] for r in rows if r["pass_recorded"]}),
                    submitted=len({r["alpha_id"] for r in rows if r["submitted"]}),
                    next_cursor=cursor+limit if cursor+limit<len(rows) else None)

    def detail(self,key):
        rows=self._refresh()
        row=next((r for r in rows if r["key"]==key),None) or next((r for r in rows if r["alpha_id"]==key),None)
        if not row:
            return None
        series=saved_pnl(self.root,row["alpha_id"],pd.DataFrame([row])) if row["alpha_id"] else None
        pnl=[] if series is None else [[str(day),float(v)] for day,v in series.itertuples(index=False,name=None)
                                        if pd.notna(v) and math.isfinite(v)]
        return dict(row,pnl=pnl)

    def gen1_history(self, query):
        """Read only account-verified term receipts and their local dated evidence."""
        scope = {k: query[k] for k in ("instrument", "region", "delay", "universe", "neutralization")}
        rows = []
        for row in _project_regular(self.root, self.account, self.path, self.ledger, probe_scope=scope):
            points = []
            if row["alpha_id"] and not row["late"] and not row["pending_reason"] and len(row["fields"]) == 1:
                series = saved_pnl(self.root, row["alpha_id"], pd.DataFrame([row]))
                if series is not None:
                    points = [[str(day), float(v)] for day, v in series.itertuples(index=False, name=None)
                              if pd.notna(v) and math.isfinite(v)]
            rows.append(dict(row, pnl=points, account_id=self.account))
        return rows

    def probe_seeds(self, key):
        """Shortlist saved, single-field probes for one Evolution workspace."""
        from .qualification import finite

        rows = self._refresh()
        anchor = next((row for row in rows if row["key"] == key and row["phase"] == "terms"), None)
        if anchor is None:
            raise LookupError

        candidates = []
        for row in rows:
            if (
                row["phase"] != "terms" or row["profile"] != anchor["profile"]
                or row["settings"] != anchor["settings"] or not row["alpha_id"]
                or not row["expression"] or row["late"] or row["pending_reason"]
                or len(row["fields"]) != 1
            ):
                continue
            metrics = row["measurements"]
            sharpe, fitness, turnover = (metrics.get(k) for k in ("sharpe", "fitness", "turnover"))
            if all(finite(n) for n in (sharpe, fitness, turnover)) and (
                sharpe >= 0.3 and fitness > 0 and 0 < turnover < 0.7
            ):
                candidates.append((-fitness, -sharpe, row["key"], row))

        seeds, field_ids, expressions = [], set(), set()
        for _, _, _, row in sorted(candidates, key=lambda entry: entry[:3]):
            field_id = row["fields"][0][1]
            expr = "".join(row["expression"].split())
            if field_id in field_ids or expr in expressions:
                continue
            pnl = saved_pnl(self.root, row["alpha_id"], pd.DataFrame([row]))
            if pnl is None or pnl.loc[np.isfinite(pnl["PnL"]), "PnL"].nunique() < 2:
                continue
            seeds.append(row)
            field_ids.add(field_id)
            expressions.add(expr)
            if len(seeds) == 4:  # Evolution accepts at most four source fields.
                break
        return seeds

    def scope(self,filters):
        # Deduplicate across reuses. New disqualifying evidence for an ID wins even outside the filter.
        with self.lock:
            candidates={r["alpha_id"] for r in self.matches(filters) if r["eligible"]}
            relevant=[r for r in self.rows if r["alpha_id"] in candidates]
            for row in relevant:
                if not row["eligible"] and row["phase"]!="terms":
                    candidates.discard(row["alpha_id"])
            return sorted(candidates),fingerprint([(r["key"],r["checks"],r["submitted"],r["notes"]) for r in relevant])

    def eligible(self,filters):
        return self.scope(filters)[0]
