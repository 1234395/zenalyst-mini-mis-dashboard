from __future__ import annotations

import csv
import itertools
import json
import re
from collections import defaultdict
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Iterable

from .parsing import clean_text, date_text, month_key, money_float, parse_date, parse_money, reference_present, similarity


def _get(row: dict, *names: str, default: str = "") -> str:
    normalized = {str(k).strip().lower(): v for k, v in row.items() if k is not None}
    for name in names:
        value = normalized.get(name.lower())
        if value is not None:
            return str(value).strip()
    return default


def _read_csv(path: Path) -> list[dict]:
    # utf-8-sig handles Excel-exported BOM files. DictReader supports quoted commas.
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def load_input_folder(folder: str | Path) -> tuple[list[dict], list[dict], list[dict]]:
    folder = Path(folder)
    sap_path = folder / "sap_invoices.csv"
    tally_path = folder / "tally_vouchers.csv"
    bank_path = folder / "bank_statement.csv"
    missing = [p.name for p in (sap_path, tally_path, bank_path) if not p.exists()]
    if missing:
        raise FileNotFoundError(f"Missing required input file(s): {', '.join(missing)} in {folder}")

    invoices = []
    for raw in _read_csv(sap_path):
        ident = _get(raw, "Document No", "Document No.", "document_no")
        if not ident:
            continue
        posting = parse_date(_get(raw, "Posting Date", "posting_date"))
        due = parse_date(_get(raw, "Due Date", "due_date"))
        invoices.append({
            "id": ident,
            "posting_date": date_text(posting),
            "document_type": _get(raw, "Document Type", "document_type").strip().title(),
            "party_id": _get(raw, "Customer/Vendor ID", "Customer Vendor ID", "party_id") or None,
            "party_name": _get(raw, "Customer/Vendor Name", "Customer Vendor Name", "party_name"),
            "reference": _get(raw, "Reference", "reference"),
            "net_amount": money_float(parse_money(_get(raw, "Net Amount", "net_amount"))),
            "gst_amount": money_float(parse_money(_get(raw, "GST Amount", "gst_amount"))),
            "gross_amount": money_float(parse_money(_get(raw, "Gross Amount", "gross_amount"))),
            "due_date": date_text(due),
            "raw": raw,
        })

    vouchers = []
    for raw in _read_csv(tally_path):
        ident = _get(raw, "Voucher No", "Voucher Number", "voucher_no")
        if not ident:
            continue
        debit = parse_money(_get(raw, "Debit", "debit"))
        credit = parse_money(_get(raw, "Credit", "credit"))
        vtype = _get(raw, "Voucher Type", "voucher_type").strip().title()
        net_movement = debit - credit  # Tally Debit=inflow, Credit=outflow.
        direction = "in" if net_movement > 0 else "out" if net_movement < 0 else None
        amount = abs(net_movement)
        vouchers.append({
            "id": ident, "date": date_text(parse_date(_get(raw, "Date", "Voucher Date", "date"))),
            "voucher_type": vtype, "party": _get(raw, "Party Ledger", "party_ledger"),
            "narration": _get(raw, "Narration", "narration"),
            "debit": money_float(debit), "credit": money_float(credit),
            "direction": direction, "amount": money_float(amount), "raw": raw,
        })

    banks = []
    for ix, raw in enumerate(_read_csv(bank_path)):
        ident = _get(raw, "Txn ID", "Transaction ID", "txn_id")
        if not ident:
            continue
        debit = parse_money(_get(raw, "Debit", "debit"))
        credit = parse_money(_get(raw, "Credit", "credit"))
        net_movement = credit - debit  # Bank Credit=inflow, Debit=outflow.
        direction = "in" if net_movement > 0 else "out" if net_movement < 0 else None
        amount = abs(net_movement)
        banks.append({
            "id": ident, "date": date_text(parse_date(_get(raw, "Txn Date", "Transaction Date", "txn_date"))),
            "value_date": date_text(parse_date(_get(raw, "Value Date", "value_date"))),
            "description": _get(raw, "Description", "description"),
            "reference": _get(raw, "Ref / Cheque No", "Ref/Cheque No", "Reference", "reference"),
            "debit": money_float(debit), "credit": money_float(credit),
            "balance": money_float(parse_money(_get(raw, "Balance", "balance"))) if _get(raw, "Balance", "balance") else None,
            "direction": direction, "amount": money_float(amount), "input_order": ix,
            "raw": raw,
        })
    return invoices, vouchers, banks


def _day_gap(a: str | None, b: str | None) -> int:
    if not a or not b:
        return 99999
    return abs((date.fromisoformat(a) - date.fromisoformat(b)).days)


def _expected_tolerance(invoice: dict) -> float:
    # The brief says TDS is deducted from the taxable (net) amount. 10% is a
    # deliberately broad candidate window; it is never sufficient by itself to match.
    return max(2.0, abs(invoice["net_amount"]) * 0.10)


def _direction_ok(invoice: dict, voucher: dict) -> bool:
    doc = invoice["document_type"].lower()
    vtype = str(voucher.get("voucher_type", "")).lower()
    return (("sales" in doc and vtype == "receipt" and voucher["direction"] == "in") or
            ("purchase" in doc and vtype == "payment" and voucher["direction"] == "out"))


def _subset_sums(items: list[dict], amount: float, amount_fn, max_items: int = 5,
                 tolerance: float = 2.0) -> list[list[dict]]:
    # Small bounded subset search: these ledgers normally combine a handful of records.
    # Keep only candidates near the target and cap combinations to avoid exponential blow-up.
    candidates = [x for x in items if amount_fn(x) > 0]
    candidates = sorted(candidates, key=lambda x: abs(amount_fn(x) - amount))[:18]
    found: list[list[dict]] = []
    for size in range(2, min(max_items, len(candidates)) + 1):
        for combo in itertools.combinations(candidates, size):
            total = sum(amount_fn(x) for x in combo)
            allowed = tolerance(combo) if callable(tolerance) else tolerance
            if abs(total - amount) <= allowed:
                found.append(list(combo))
                if len(found) > 5:
                    return found
    return found


def reconcile(invoices: list[dict], vouchers: list[dict], banks: list[dict]) -> tuple[list[dict], dict]:
    """Deterministic, explainable, multi-pass matching. Ambiguity is retained for review."""
    links: list[dict] = []
    review_links: list[dict] = []
    review: dict[tuple[str, str], str] = {}
    amount_mismatch: dict[tuple[str, str], str] = {}
    deferred_mismatch: list[tuple[dict, dict, str]] = []
    inv_to_vouchers: dict[str, set[str]] = defaultdict(set)
    voucher_to_invoices: dict[str, set[str]] = defaultdict(set)
    voucher_to_banks: dict[str, set[str]] = defaultdict(set)
    bank_to_vouchers: dict[str, set[str]] = defaultdict(set)
    invoice_by_id = {x["id"]: x for x in invoices}
    voucher_by_id = {x["id"]: x for x in vouchers}
    bank_by_id = {x["id"]: x for x in banks}
    # Exclude repeated source vouchers from match candidates; retain them for exception output.
    fingerprints = defaultdict(list)
    for v in vouchers:
        fp = (v.get("date"), v.get("direction"), round(v.get("amount", 0), 2),
              clean_text(v.get("party")), clean_text(v.get("narration")))
        fingerprints[fp].append(v["id"])
    duplicate_ids = {ident for ids in fingerprints.values() if len(ids) > 1 for ident in sorted(ids)[1:]}
    matchable_vouchers = [v for v in vouchers if v["id"] not in duplicate_ids]

    def add_inv_v(inv: dict, vou: dict, mtype: str, confidence: float, reason: str):
        if vou["id"] in inv_to_vouchers[inv["id"]]:
            return
        inv_to_vouchers[inv["id"]].add(vou["id"])
        voucher_to_invoices[vou["id"]].add(inv["id"])
        links.append({"left_source": "sap", "left_id": inv["id"], "right_source": "tally",
                      "right_id": vou["id"], "match_type": mtype,
                      "confidence": round(max(0.0, min(1.0, confidence)), 2), "reason": reason})

    def add_review_edge(left_source: str, left_id: str, right_source: str, right_id: str,
                        confidence: float, reason: str) -> None:
        review_links.append({"left_source": left_source, "left_id": left_id,
            "right_source": right_source, "right_id": right_id, "match_type": "review",
            "confidence": round(max(0.0, min(1.0, confidence)), 2), "reason": reason})

    # Pass 1: explicit invoice reference in voucher narration / ledger.
    # Multiple explicit vouchers can be instalments; a single oversized voucher may
    # instead be one combined payment for several invoices, handled in Pass 3.
    for inv in invoices:
        ref = inv.get("reference")
        if not ref:
            continue
        ref_candidates = [v for v in matchable_vouchers if _direction_ok(inv, v) and
                          reference_present(ref, f"{v['narration']} {v['party']}")]
        ref_candidates = [v for v in ref_candidates if _day_gap(inv.get("posting_date"), v.get("date")) <= 730]
        if not ref_candidates:
            continue
        if len(ref_candidates) > 1:
            # Every voucher carries the invoice reference. These are partial/instalment
            # payments even if the combined amount does not close the invoice yet.
            for vou in ref_candidates:
                add_inv_v(inv, vou, "fuzzy", 0.92,
                          f"Invoice reference {ref} found in multiple Tally vouchers; treated as instalment settlement")
            continue

        vou = ref_candidates[0]
        delta = inv["gross_amount"] - vou["amount"]
        tolerance = _expected_tolerance(inv)
        narration_text = clean_text(f"{vou['narration']} {vou['party']}")
        partial_marker = any(token in narration_text.split() for token in
                             ("part", "partial", "advance", "instalment", "installment"))
        if abs(delta) <= tolerance:
            add_inv_v(inv, vou, "exact", 1.0, f"Invoice reference {ref} found in Tally narration or ledger")
        elif delta > tolerance and partial_marker:
            add_inv_v(inv, vou, "fuzzy", 0.90,
                      f"Invoice reference {ref} found with a PART/instalment marker; treated as a partial payment")
        elif delta > tolerance:
            note = f"Reference {ref} is present, but voucher is short by ₹{delta:.2f} without an instalment marker; verify partial payment or amount entry"
            amount_mismatch[("sap", inv["id"])] = note
            amount_mismatch[("tally", vou["id"])] = note
        else:
            # The voucher exceeds this invoice's gross amount. It may be a combined
            # voucher, so defer the mismatch decision until the subset-sum pass.
            deferred_mismatch.append((inv, vou,
                f"Reference {ref} is present, but voucher exceeds this invoice by ₹{abs(delta):.2f}; verify combined allocation or amount entry"))

    # Pass 2: safe one-invoice / one-voucher candidates using party + amount + date.
    candidates = []
    for inv in invoices:
        for vou in matchable_vouchers:
            if not _direction_ok(inv, vou) or vou["id"] in inv_to_vouchers[inv["id"]]:
                continue
            gap = _day_gap(inv.get("posting_date"), vou.get("date"))
            if gap > 365:
                continue
            party = similarity(inv.get("party_name"), vou.get("party"))
            delta = abs(inv["gross_amount"] - vou["amount"])
            tolerance = _expected_tolerance(inv)
            amount_fit = delta <= tolerance
            # Amount alone is never enough; party evidence is mandatory.
            if party >= 0.58 and amount_fit:
                amount_score = max(0.0, 1 - delta / max(tolerance, 1))
                date_score = max(0.0, 1 - gap / 365)
                score = 0.58 * party + 0.32 * amount_score + 0.10 * date_score
                candidates.append((score, inv, vou, delta))
    candidates.sort(key=lambda x: x[0], reverse=True)
    used_one_to_one: set[str] = set()
    for score, inv, vou, delta in candidates:
        if inv["id"] in used_one_to_one or vou["id"] in voucher_to_invoices:
            continue
        # If top candidates are too close, do not guess.
        near = [x for x in candidates if x[1]["id"] == inv["id"] and x[2]["id"] != vou["id"] and abs(x[0] - score) < 0.035]
        competing_invoices = [x for x in candidates if x[2]["id"] == vou["id"] and x[1]["id"] != inv["id"] and abs(x[0] - score) < 0.035]
        if near:
            reason = "Ambiguous: more than one Tally voucher has a similar party/amount/date score"
            review[("sap", inv["id"])] = reason
            for candidate in [x for x in candidates if x[1]["id"] == inv["id"]]:
                add_review_edge("sap", inv["id"], "tally", candidate[2]["id"], candidate[0], reason)
            continue
        if competing_invoices:
            reason = "Ambiguous: more than one SAP invoice has a similar party/amount/date score for this voucher"
            review[("tally", vou["id"])] = reason
            for candidate in [x for x in candidates if x[2]["id"] == vou["id"]]:
                add_review_edge("sap", candidate[1]["id"], "tally", vou["id"], candidate[0], reason)
            continue
        add_inv_v(inv, vou, "fuzzy", score, "Party similarity, gross amount within a plausible TDS range, and date window")
        used_one_to_one.add(inv["id"])

    # Pass 3: one voucher settling several invoices (unique subset only).
    for vou in matchable_vouchers:
        if vou["id"] in voucher_to_invoices or vou["direction"] not in {"in", "out"}:
            continue
        pool = []
        for inv in invoices:
            if not _direction_ok(inv, vou) or inv_to_vouchers.get(inv["id"]):
                continue
            if _day_gap(inv.get("posting_date"), vou.get("date")) > 365:
                continue
            party = similarity(inv.get("party_name"), vou.get("party"))
            ref_ok = reference_present(inv.get("reference"), f"{vou['narration']} {vou['party']}")
            if party >= 0.48 or ref_ok:
                pool.append(inv)
        if len(pool) < 2:
            continue
        combos = _subset_sums(pool, vou["amount"], lambda x: x["gross_amount"],
                              max_items=5, tolerance=lambda combo: max(2.0, sum(x["net_amount"] for x in combo) * 0.10))
        # Strictly require a unique subset; otherwise mark it for human review.
        unique = {tuple(sorted(x["id"] for x in c)): c for c in combos}
        if len(unique) == 1:
            combo = next(iter(unique.values()))
            for inv in combo:
                add_inv_v(inv, vou, "fuzzy", 0.82, "Unique invoice subset sums to the combined Tally voucher (TDS tolerance applied)")
        elif len(unique) > 1:
            reason = "Ambiguous: multiple invoice combinations could explain this combined voucher"
            review[("tally", vou["id"])] = reason
            candidate_ids = {inv["id"] for combo in unique.values() for inv in combo}
            for invoice_id in sorted(candidate_ids):
                add_review_edge("sap", invoice_id, "tally", vou["id"], 0.5, reason)

    # Resolve over-sized explicit-reference candidates after combined-voucher matching.
    for inv, vou, note in deferred_mismatch:
        ambiguous = ("tally", vou["id"]) in review
        if not ambiguous and (vou["id"] not in voucher_to_invoices or inv["id"] not in inv_to_vouchers):
            amount_mismatch[("sap", inv["id"])] = note
            amount_mismatch[("tally", vou["id"])] = note

    # Tally -> bank: exact amount, compatible direction, close date, and text evidence.
    bank_candidates = []
    for vou in matchable_vouchers:
        if vou["direction"] not in {"in", "out"} or not vou.get("date"):
            continue
        for bank in banks:
            if bank["direction"] != vou["direction"] or not bank.get("date"):
                continue
            gap_signed = (date.fromisoformat(bank["date"]) - date.fromisoformat(vou["date"])).days
            if gap_signed < -2 or gap_signed > 7:
                continue
            delta = abs(vou["amount"] - bank["amount"])
            party = similarity(vou.get("party"), bank.get("description"))
            ref_ok = reference_present(vou.get("voucher_no"), bank.get("description")) or reference_present(vou.get("narration"), bank.get("description"))
            # Exact amount plus either a textual clue or a uniquely plausible date-window candidate.
            if delta <= 1.0 and (party >= 0.28 or ref_ok):
                score = 0.60 + 0.25 * min(party, 1.0) + 0.15 * max(0.0, 1 - abs(gap_signed) / 7)
                bank_candidates.append((score, vou, bank, delta, party))
    bank_candidates.sort(key=lambda x: x[0], reverse=True)
    for score, vou, bank, delta, party in bank_candidates:
        if vou["id"] in voucher_to_banks or bank["id"] in bank_to_vouchers:
            continue
        close = [x for x in bank_candidates if x[1]["id"] == vou["id"] and x[2]["id"] != bank["id"] and abs(x[0] - score) < 0.03]
        competing_vouchers = [x for x in bank_candidates if x[2]["id"] == bank["id"] and x[1]["id"] != vou["id"] and abs(x[0] - score) < 0.03]
        if close:
            reason = "Ambiguous: more than one bank line is an equally plausible settlement"
            review[("tally", vou["id"])] = reason
            for candidate in [x for x in bank_candidates if x[1]["id"] == vou["id"]]:
                add_review_edge("tally", vou["id"], "bank", candidate[2]["id"], candidate[0], reason)
            continue
        if competing_vouchers:
            reason = "Ambiguous: more than one Tally voucher is an equally plausible match for this bank line"
            review[("bank", bank["id"])] = reason
            for candidate in [x for x in bank_candidates if x[2]["id"] == bank["id"]]:
                add_review_edge("tally", candidate[1]["id"], "bank", bank["id"], candidate[0], reason)
            continue
        voucher_to_banks[vou["id"]].add(bank["id"])
        bank_to_vouchers[bank["id"]].add(vou["id"])

    # Pass 5: multiple Tally vouchers settled by one bank line. Use a unique subset.
    for bank in banks:
        if bank["id"] in bank_to_vouchers or bank["direction"] not in {"in", "out"}:
            continue
        pool = []
        for vou in matchable_vouchers:
            if vou["direction"] != bank["direction"] or vou["id"] in voucher_to_banks or not vou.get("date"):
                continue
            if _day_gap(vou.get("date"), bank.get("date")) > 7:
                continue
            if similarity(vou.get("party"), bank.get("description")) >= 0.30:
                pool.append(vou)
        combos = _subset_sums(pool, bank["amount"], lambda x: x["amount"], max_items=6, tolerance=1.0)
        unique = {tuple(sorted(x["id"] for x in c)): c for c in combos}
        if len(unique) == 1:
            for vou in next(iter(unique.values())):
                voucher_to_banks[vou["id"]].add(bank["id"])
                bank_to_vouchers[bank["id"]].add(vou["id"])
        elif len(unique) > 1:
            reason = "Ambiguous: multiple Tally voucher combinations sum to this bank line"
            review[("bank", bank["id"])] = reason
            candidate_ids = {vou["id"] for combo in unique.values() for vou in combo}
            for voucher_id in sorted(candidate_ids):
                add_review_edge("tally", voucher_id, "bank", bank["id"], 0.5, reason)

    # Pass 6: one Tally voucher settled by multiple bank lines (partial transfers).
    for vou in matchable_vouchers:
        if vou["id"] in voucher_to_banks or vou["direction"] not in {"in", "out"}:
            continue
        pool = [b for b in banks if b["direction"] == vou["direction"] and b["id"] not in bank_to_vouchers
                and _day_gap(vou.get("date"), b.get("date")) <= 7
                and similarity(vou.get("party"), b.get("description")) >= 0.30]
        combos = _subset_sums(pool, vou["amount"], lambda x: x["amount"], max_items=5, tolerance=1.0)
        unique = {tuple(sorted(x["id"] for x in c)): c for c in combos}
        if len(unique) == 1:
            for bank in next(iter(unique.values())):
                voucher_to_banks[vou["id"]].add(bank["id"])
                bank_to_vouchers[bank["id"]].add(vou["id"])
        elif len(unique) > 1:
            reason = "Ambiguous: multiple bank-line combinations sum to this Tally voucher"
            review[("tally", vou["id"])] = reason
            candidate_ids = {bank["id"] for combo in unique.values() for bank in combo}
            for bank_id in sorted(candidate_ids):
                add_review_edge("tally", vou["id"], "bank", bank_id, 0.5, reason)

    # Export ambiguous candidate edges with match_type=review. They do not populate
    # accepted-link maps, affect allocations, or reduce unreconciled counts.
    accepted_pairs = {(x["left_source"], x["left_id"], x["right_source"], x["right_id"]) for x in links}
    seen_review = set()
    for edge in review_links:
        key = (edge["left_source"], edge["left_id"], edge["right_source"], edge["right_id"])
        if key not in accepted_pairs and key not in seen_review:
            links.append(edge)
            seen_review.add(key)

    # Assign one stable payment-group ID to each SAP<->Tally relationship; propagate it
    # to the Tally<->bank edge. A bank line can legitimately be shared by different groups.
    group_for_pair: dict[tuple[str, str], str] = {}
    group_counter = 1
    for link in links:
        pair = (link["left_id"], link["right_id"])
        if pair not in group_for_pair:
            group_for_pair[pair] = f"M{group_counter:05d}"
            group_counter += 1
        link["match_id"] = group_for_pair[pair]

    for voucher_id, bank_ids in voucher_to_banks.items():
        invoice_ids = sorted(voucher_to_invoices.get(voucher_id, []))
        groups = [group_for_pair[(inv_id, voucher_id)] for inv_id in invoice_ids]
        if not groups:
            groups = [f"M{group_counter:05d}"]
            group_counter += 1
        for bank_id in sorted(bank_ids):
            for group_id in groups:
                links.append({"match_id": group_id, "left_source": "tally", "left_id": voucher_id,
                    "right_source": "bank", "right_id": bank_id, "match_type": "exact" if abs(voucher_by_id[voucher_id]["amount"] - bank_by_id[bank_id]["amount"]) <= 1 else "fuzzy",
                    "confidence": 1.0 if abs(voucher_by_id[voucher_id]["amount"] - bank_by_id[bank_id]["amount"]) <= 1 else 0.8,
                    "reason": "Same direction, amount, party/reference evidence and settlement date window"})

    context = {
        "review": review,
        "amount_mismatch": amount_mismatch,
        "inv_to_vouchers": inv_to_vouchers,
        "voucher_to_invoices": voucher_to_invoices,
        "voucher_to_banks": voucher_to_banks,
        "bank_to_vouchers": bank_to_vouchers,
    }
    return links, context


def build_exceptions(invoices: list[dict], vouchers: list[dict], banks: list[dict],
                     links: list[dict], context: dict) -> list[dict]:
    exceptions = []
    linked = defaultdict(set)
    for l in links:
        linked[(l["left_source"], l["left_id"])].add((l["right_source"], l["right_id"]))
        linked[(l["right_source"], l["right_id"])].add((l["left_source"], l["left_id"]))
    review = context["review"]
    for (source, ident), note in context.get("amount_mismatch", {}).items():
        exceptions.append({"source": source, "record_id": ident, "exception_type": "amount_mismatch", "note": note})

    # Duplicate voucher detection uses normalized date, direction, value, party and narration.
    fingerprints = defaultdict(list)
    for v in vouchers:
        fp = (v.get("date"), v.get("direction"), round(v.get("amount", 0), 2),
              clean_text(v.get("party")), clean_text(v.get("narration")))
        fingerprints[fp].append(v["id"])
    duplicate_ids = {}
    for ids in fingerprints.values():
        if len(ids) > 1:
            canonical = sorted(ids)[0]
            for duplicate in sorted(ids)[1:]:
                duplicate_ids[duplicate] = canonical

    for source, ident in sorted(review):
        note = review[(source, ident)]
        exceptions.append({"source": source, "record_id": ident, "exception_type": "needs_review", "note": note})

    dated = [v["date"] for v in vouchers if v.get("date")] + [b["date"] for b in banks if b.get("date")]
    as_of_date = max(dated) if dated else date.today().isoformat()
    for v in vouchers:
        if v["id"] in duplicate_ids:
            exceptions.append({"source": "tally", "record_id": v["id"], "exception_type": "duplicate",
                "note": f"Duplicate of voucher {duplicate_ids[v['id']]} (same date, direction, amount, party and narration)"})
            continue
        if not context["voucher_to_banks"].get(v["id"]):
            gap = _day_gap(v.get("date"), as_of_date) if v.get("date") else 99999
            if gap > 7:
                detail = ("Invoice-linked Tally voucher has no bank-statement settlement" if context["voucher_to_invoices"].get(v["id"])
                          else "No bank-statement settlement found; confirm whether this is a valid non-bank voucher or an unposted movement")
                exceptions.append({"source": "tally", "record_id": v["id"], "exception_type": "unmatched", "note": detail})

    for b in banks:
        if b["id"] not in context["bank_to_vouchers"]:
            exceptions.append({"source": "bank", "record_id": b["id"], "exception_type": "unmatched",
                "note": "Bank movement has no linked Tally voucher; book or explain this item (for example, bank charge/interest)"})

    # Preserve one row per record/type. Prefer review over generic unmatched when uncertain.
    priority = {"duplicate": 0, "amount_mismatch": 1, "needs_review": 2, "unmatched": 3}
    unique = {}
    for e in exceptions:
        key = (e["source"], e["record_id"])
        current = unique.get(key)
        if current is None or priority.get(e["exception_type"], 9) < priority.get(current["exception_type"], 9):
            unique[key] = e
    return sorted(unique.values(), key=lambda e: (e["source"], e["record_id"]))


def calculate_mis(invoices: list[dict], vouchers: list[dict], banks: list[dict],
                  links: list[dict], context: dict) -> dict:
    months = set()
    bank_dates = [date.fromisoformat(x["date"]) for x in banks if x.get("date")]
    period_start = min(bank_dates).replace(day=1) if bank_dates else date(2026, 7, 1)
    for x in invoices:
        d = date.fromisoformat(x["posting_date"]) if x.get("posting_date") else None
        mk = month_key(d) if d and d >= period_start else None
        if mk:
            months.add(mk)
    for x in banks:
        d = date.fromisoformat(x["date"]) if x.get("date") else None
        mk = month_key(d) if d and d >= period_start else None
        if mk:
            months.add(mk)
    for x in vouchers:
        d = date.fromisoformat(x["date"]) if x.get("date") else None
        mk = month_key(d) if d and d >= period_start else None
        if mk:
            months.add(mk)
    if not months:
        return {}

    # Derive matched cash per invoice from SAP-Tally links. For multiple invoices against
    # one voucher, allocate that voucher proportionally to linked invoice gross values.
    inv_by_id = {x["id"]: x for x in invoices}
    vou_by_id = {x["id"]: x for x in vouchers}
    summaries = {}
    for mk in sorted(months):
        year, month = map(int, mk.split("-"))
        end = date(year, month, 1)
        if month == 12:
            end = date(year + 1, 1, 1)
        else:
            end = date(year, month + 1, 1)
        end = end.fromordinal(end.toordinal() - 1)
        month_invoices = [x for x in invoices if x.get("posting_date", "")[:7] == mk]
        revenue = sum(x["net_amount"] for x in month_invoices if x["document_type"].lower() == "sales")
        expenses = sum(x["net_amount"] for x in month_invoices if x["document_type"].lower() == "purchase")
        month_banks = [x for x in banks if x.get("date") and x["date"][:7] == mk]
        net_cash_flow = sum(x["credit"] - x["debit"] for x in month_banks)
        last_bank = max(month_banks, key=lambda x: (x.get("date") or "", x.get("input_order", 0)), default=None)
        closing = last_bank["balance"] if last_bank else 0.0

        matched_cash = defaultdict(float)
        for voucher_id, invoice_ids in context["voucher_to_invoices"].items():
            voucher = vou_by_id[voucher_id]
            if not voucher.get("date") or date.fromisoformat(voucher["date"]) > end:
                continue
            valid = [i for i in invoice_ids if i in inv_by_id]
            if not valid:
                continue
            total_gross = sum(max(0.0, inv_by_id[i]["gross_amount"]) for i in valid)
            amount = voucher["amount"]
            for i in valid:
                share = (inv_by_id[i]["gross_amount"] / total_gross) if total_gross else 1 / len(valid)
                matched_cash[i] += amount * share

        receivables = 0.0
        payables = 0.0
        for inv in invoices:
            if not inv.get("posting_date") or date.fromisoformat(inv["posting_date"]) > end:
                continue
            paid_cash = matched_cash.get(inv["id"], 0.0)
            # TDS reduces cash but settles a portion of the invoice. For a substantially
            # settled invoice, treat the small gross-vs-cash delta as TDS rather than debt.
            gross = inv["gross_amount"]
            net = max(inv["net_amount"], 0.0)
            tds_ceiling = net * 0.10
            if paid_cash >= gross - tds_ceiling - 1.0:
                paid_value = gross
            else:
                paid_value = min(gross, paid_cash)
            outstanding = max(0.0, gross - paid_value)
            if inv["document_type"].lower() == "sales":
                receivables += outstanding
            elif inv["document_type"].lower() == "purchase":
                payables += outstanding

        vendors = defaultdict(float)
        for inv in month_invoices:
            if inv["document_type"].lower() == "purchase":
                vendors[inv.get("party_name") or inv.get("party_id") or "Unknown"] += inv["net_amount"]
        top = sorted(vendors.items(), key=lambda kv: (-kv[1], kv[0].lower()))[:5]

        # Unreconciled items are bank lines without a Tally link through month end.
        unreconciled = []
        for b in banks:
            if not b.get("date") or date.fromisoformat(b["date"]) > end:
                continue
            book_links = context["bank_to_vouchers"].get(b["id"], set())
            booked_by_end = any(vou_by_id[v_id].get("date") and date.fromisoformat(vou_by_id[v_id]["date"]) <= end
                                for v_id in book_links)
            if not booked_by_end:
                unreconciled.append(b)
        summaries[mk] = {
            "revenue": round(revenue, 2), "expenses": round(expenses, 2),
            "net_cash_flow": round(net_cash_flow, 2), "closing_bank_balance": round(closing, 2),
            "receivables_outstanding": round(receivables, 2), "payables_outstanding": round(payables, 2),
            "top_5_vendors": [{"vendor": name, "net_amount": round(amount, 2)} for name, amount in top],
            "unreconciled_count": len(unreconciled),
            "unreconciled_amount": round(sum(abs(b["amount"]) for b in unreconciled), 2),
        }
    return summaries


def write_outputs(output_dir: str | Path, links: list[dict], exceptions: list[dict], summary: dict) -> None:
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    match_fields = ["match_id", "left_source", "left_id", "right_source", "right_id", "match_type", "confidence", "reason"]
    with (output / "matches.csv").open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=match_fields)
        writer.writeheader()
        for x in links:
            writer.writerow({k: x.get(k, "") for k in match_fields})
    exception_fields = ["source", "record_id", "exception_type", "note"]
    with (output / "exceptions.csv").open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=exception_fields)
        writer.writeheader()
        for x in exceptions:
            writer.writerow({k: x.get(k, "") for k in exception_fields})
    with (output / "mis_summary.json").open("w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
        f.write("\n")
