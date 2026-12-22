"""Explicit writes to the existing Alpha deduplication registry."""
import sqlite3
from contextlib import closing
from datetime import UTC, datetime

from .result_reader import connect_readonly, fingerprint, unique_rows


def update_registry(path, history, verified):
    stamp = datetime.now(UTC).isoformat(timespec="seconds")
    exact_ids = {row[2] for row in verified}
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS verified_payloads (
                account_key TEXT NOT NULL, fingerprint TEXT NOT NULL, alpha_id TEXT NOT NULL,
                payload TEXT NOT NULL, source_ref TEXT NOT NULL, indexed_at TEXT NOT NULL,
                PRIMARY KEY (account_key, fingerprint)
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS observed_alphas (
                alpha_id TEXT PRIMARY KEY, expression TEXT, source_ref TEXT NOT NULL,
                has_verified_payload INTEGER NOT NULL, last_indexed_at TEXT NOT NULL
            )
        """)
        db.executemany("""
            INSERT INTO verified_payloads VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_key, fingerprint) DO NOTHING
        """, [(*row, stamp) for row in verified])
        best = unique_rows(history).drop_duplicates("alpha_id")
        db.executemany("""
            INSERT INTO observed_alphas VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(alpha_id) DO UPDATE SET
                expression = COALESCE(excluded.expression, observed_alphas.expression),
                source_ref = excluded.source_ref,
                has_verified_payload = MAX(observed_alphas.has_verified_payload, excluded.has_verified_payload),
                last_indexed_at = excluded.last_indexed_at
        """, [(row.alpha_id, row.expr if isinstance(row.expr, str) else None, row.ref,
               int(row.alpha_id in exact_ids), stamp) for row in best.itertuples()])
        db.execute("""
            UPDATE observed_alphas SET has_verified_payload=1
            WHERE alpha_id IN (SELECT alpha_id FROM verified_payloads)
        """)
        exact_count = db.execute("SELECT count(*) FROM verified_payloads").fetchone()[0]
        review_count = db.execute("SELECT count(*) FROM observed_alphas WHERE has_verified_payload=0").fetchone()[0]
    return exact_count, review_count


def lookup_registered_payload(path, account_key, payload):
    with closing(connect_readonly(path)) as db:
        match = db.execute("""
            SELECT alpha_id, source_ref FROM verified_payloads
            WHERE account_key=? AND fingerprint=?
        """, (account_key, fingerprint(payload))).fetchone()
    return match


def registry_summary(path):
    if not path.is_file():
        return "Chưa có sổ đăng ký. Bấm Cập nhật sổ để tạo."
    try:
        with closing(connect_readonly(path)) as db:
            exact = db.execute("SELECT count(*) FROM verified_payloads").fetchone()[0]
            review = db.execute("SELECT count(*) FROM observed_alphas WHERE has_verified_payload=0").fetchone()[0]
        return f"Sổ đăng ký có {exact:,} payload xác minh và {review:,} Alpha ID cần đối chiếu."
    except sqlite3.Error:
        return "Sổ đăng ký hiện chưa đọc được. Có thể thử cập nhật lại."
