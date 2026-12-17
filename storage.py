from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Iterable

SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS parties (
    party_key TEXT PRIMARY KEY,
    canonical_name TEXT NOT NULL,
    sap_party_id TEXT
);
CREATE TABLE IF NOT EXISTS invoices (
    document_no TEXT PRIMARY KEY,
    posting_date TEXT,
    document_type TEXT NOT NULL,
    party_id TEXT,
    party_name TEXT,
    reference TEXT,
    net_amount REAL NOT NULL,
    gst_amount REAL NOT NULL,
    gross_amount REAL NOT NULL,
    due_date TEXT,
    raw_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS vouchers (
    voucher_no TEXT PRIMARY KEY,
    txn_date TEXT,
    voucher_type TEXT NOT NULL,
    party_ledger TEXT,
    narration TEXT,
    debit REAL NOT NULL,
    credit REAL NOT NULL,
    direction TEXT,
    amount REAL NOT NULL,
    raw_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bank_lines (
    txn_id TEXT PRIMARY KEY,
    txn_date TEXT,
    value_date TEXT,
    description TEXT,
    reference TEXT,
    debit REAL NOT NULL,
    credit REAL NOT NULL,
    balance REAL,
    direction TEXT,
    amount REAL NOT NULL,
    input_order INTEGER NOT NULL,
    raw_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS links (
    link_id INTEGER PRIMARY KEY AUTOINCREMENT,
    left_source TEXT NOT NULL,
    left_id TEXT NOT NULL,
    right_source TEXT NOT NULL,
    right_id TEXT NOT NULL,
    match_type TEXT NOT NULL,
    confidence REAL NOT NULL,
    reason TEXT NOT NULL,
    match_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_invoices_month ON invoices(posting_date);
CREATE INDEX IF NOT EXISTS idx_vouchers_date ON vouchers(txn_date);
CREATE INDEX IF NOT EXISTS idx_bank_date ON bank_lines(txn_date);
CREATE INDEX IF NOT EXISTS idx_links_left ON links(left_source, left_id);
CREATE INDEX IF NOT EXISTS idx_links_right ON links(right_source, right_id);
"""


def connect(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def _json(row: dict) -> str:
    return json.dumps(row, ensure_ascii=False, default=str, sort_keys=True)


def upsert_invoices(conn: sqlite3.Connection, rows: Iterable[dict]) -> None:
    sql = """INSERT INTO invoices VALUES(?,?,?,?,?,?,?,?,?,?,?)
    ON CONFLICT(document_no) DO UPDATE SET posting_date=excluded.posting_date,
    document_type=excluded.document_type, party_id=excluded.party_id,
    party_name=excluded.party_name, reference=excluded.reference,
    net_amount=excluded.net_amount, gst_amount=excluded.gst_amount,
    gross_amount=excluded.gross_amount, due_date=excluded.due_date,
    raw_json=excluded.raw_json"""
    for r in rows:
        conn.execute(sql, (r["id"], r["posting_date"], r["document_type"], r["party_id"],
            r["party_name"], r["reference"], r["net_amount"], r["gst_amount"],
            r["gross_amount"], r["due_date"], _json(r["raw"])))


def upsert_vouchers(conn: sqlite3.Connection, rows: Iterable[dict]) -> None:
    sql = """INSERT INTO vouchers VALUES(?,?,?,?,?,?,?,?,?,?)
    ON CONFLICT(voucher_no) DO UPDATE SET txn_date=excluded.txn_date,
    voucher_type=excluded.voucher_type, party_ledger=excluded.party_ledger,
    narration=excluded.narration, debit=excluded.debit, credit=excluded.credit,
    direction=excluded.direction, amount=excluded.amount, raw_json=excluded.raw_json"""
    for r in rows:
        conn.execute(sql, (r["id"], r["date"], r["voucher_type"], r["party"], r["narration"],
            r["debit"], r["credit"], r["direction"], r["amount"], _json(r["raw"])))


def upsert_bank(conn: sqlite3.Connection, rows: Iterable[dict]) -> None:
    sql = """INSERT INTO bank_lines VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
    ON CONFLICT(txn_id) DO UPDATE SET txn_date=excluded.txn_date,
    value_date=excluded.value_date, description=excluded.description,
    reference=excluded.reference, debit=excluded.debit, credit=excluded.credit,
    balance=excluded.balance, direction=excluded.direction, amount=excluded.amount,
    input_order=excluded.input_order, raw_json=excluded.raw_json"""
    for r in rows:
        conn.execute(sql, (r["id"], r["date"], r["value_date"], r["description"], r["reference"],
            r["debit"], r["credit"], r["balance"], r["direction"], r["amount"],
            r["input_order"], _json(r["raw"])))


def refresh_parties(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM parties")
    for row in conn.execute("SELECT DISTINCT party_id, party_name FROM invoices WHERE party_name IS NOT NULL"):
        key = row["party_id"] or row["party_name"].lower()
        conn.execute("INSERT OR REPLACE INTO parties VALUES(?,?,?)", (key, row["party_name"], row["party_id"]))


def load_records(conn: sqlite3.Connection) -> tuple[list[dict], list[dict], list[dict]]:
    invoices = []
    for row in conn.execute("SELECT * FROM invoices ORDER BY posting_date, document_no"):
        item = dict(row)
        item["id"] = item["document_no"]
        invoices.append(item)
    vouchers = []
    for row in conn.execute("SELECT * FROM vouchers ORDER BY txn_date, voucher_no"):
        item = dict(row)
        item["id"] = item["voucher_no"]
        item["date"] = item["txn_date"]
        item["party"] = item["party_ledger"]
        vouchers.append(item)
    banks = []
    for row in conn.execute("SELECT * FROM bank_lines ORDER BY txn_date, input_order"):
        item = dict(row)
        item["id"] = item["txn_id"]
        item["date"] = item["txn_date"]
        banks.append(item)
    return invoices, vouchers, banks


def replace_links(conn: sqlite3.Connection, links: list[dict]) -> None:
    conn.execute("DELETE FROM links")
    conn.executemany("""INSERT INTO links(left_source,left_id,right_source,right_id,
        match_type,confidence,reason,match_id) VALUES(?,?,?,?,?,?,?,?)""",
        [(x["left_source"], x["left_id"], x["right_source"], x["right_id"],
          x["match_type"], x["confidence"], x["reason"], x.get("match_id")) for x in links])
