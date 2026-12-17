from __future__ import annotations

import csv
import json
import os
import re
from collections import defaultdict
from pathlib import Path

from .parsing import clean_text, similarity, reference_present

RULE_SCHEMA = {
    "version": 1,
    "party_aliases": [{"alias": "text", "party_id": "SAP party ID"}],
    "category_rules": [{"source": "sap|tally|bank|*", "contains": ["keyword"], "category": "label"}],
    "reference_rules": [{"source": "sap|tally|bank|*", "contains": ["optional keyword"],
                         "pattern": "regex with named or first capture group", "template": "output format"}],
    "flag_rules": [{"source": "sap|tally|bank|*", "field": "description|narration|reference|party",
                    "contains": ["keyword"], "flag": "flag-name"}],
    "amount_fields": {"sap": "gross_amount", "tally": "amount", "bank": "amount"},
    "default_categories": {"sap_sales": "label", "sap_purchase": "label", "tally_receipt": "label",
                            "tally_payment": "label", "bank_in": "label", "bank_out": "label"}
}


def compile_rules(rule_path: str | Path, output_dir: str | Path) -> dict:
    text = Path(rule_path).read_text(encoding="utf-8")
    # A reviewed compiled file can be supplied alongside the Markdown rules to avoid an API call.
    explicit = re.search(r"```json\s*(\{.*?\})\s*```", text, re.S)
    if explicit:
        config = json.loads(explicit.group(1))
    else:
        api_key = os.getenv("OPENAI_API_KEY") or os.getenv("ZENALYST_API_KEY")
        if not api_key:
            raise RuntimeError("--rules requires OPENAI_API_KEY (or ZENALYST_API_KEY), unless the Markdown contains a reviewed ```json rules block.")
        try:
            from openai import OpenAI
        except ImportError as exc:
            raise RuntimeError("Install the optional OpenAI SDK with: pip install openai") from exc
        client = OpenAI(api_key=api_key)
        prompt = f"""Convert the finance rules below into a deterministic JSON rule configuration.
Return JSON only, conforming to this schema and semantics:
{json.dumps(RULE_SCHEMA, ensure_ascii=False)}

Rules must be executable, not prose. Preserve thresholds and exceptions literally. For reference_rules,
use Python-compatible regular expressions; template may use {{1}} for the first capture group or named
capture placeholders such as {{bill}}. Add aliases only when the rule clearly establishes them. Do not
invent a party ID, category or reference. If a rule is ambiguous or contradictory, add an item to
'ambiguities' with the issue and affected field; do not guess. Include empty arrays/maps when absent.

MARKDOWN RULES:\n{text}"""
        response = client.chat.completions.create(
            model=os.getenv("ZENALYST_RULE_MODEL", "gpt-4o-mini"),
            messages=[{"role": "system", "content": "You compile natural-language finance rules into deterministic structured configuration."},
                      {"role": "user", "content": prompt}],
            response_format={"type": "json_object"},
            temperature=0,
        )
        config = json.loads(response.choices[0].message.content or "{}")

    config.setdefault("party_aliases", [])
    config.setdefault("category_rules", [])
    config.setdefault("reference_rules", [])
    config.setdefault("flag_rules", [])
    config.setdefault("amount_fields", {"sap": "gross_amount", "tally": "amount", "bank": "amount"})
    config.setdefault("default_categories", {})
    config.setdefault("ambiguities", [])
    # Validate regexes once before the rule set is approved/applied.
    for rule in config["reference_rules"]:
        re.compile(rule.get("pattern", ""))
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "compiled_rules.json").write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return config


def _rule_matches(rule: dict, source: str, text: str) -> bool:
    if rule.get("source", "*") not in {"*", source}:
        return False
    haystack = clean_text(text)
    return all(clean_text(term) in haystack for term in rule.get("contains", []))


def _find_party_id(text: str, parties: list[dict], aliases: list[dict]) -> str:
    normalized = clean_text(text)
    for alias in aliases:
        alias_text = clean_text(alias.get("alias"))
        if alias_text and alias_text in normalized:
            return str(alias.get("party_id", ""))

    stop = {"pvt", "private", "limited", "ltd", "company", "co", "the", "and", "services", "service"}
    text_tokens = set(normalized.split())
    scored = []
    for party in parties:
        if not party.get("party_id"):
            continue
        name_tokens = [t for t in clean_text(party.get("party_name")).split() if t not in stop]
        hits = 0
        for name_token in name_tokens:
            if any(name_token == token or (len(name_token) >= 4 and token.startswith(name_token[:4])) or
                   (len(token) >= 4 and name_token.startswith(token[:4])) for token in text_tokens):
                hits += 1
        overlap = hits / max(1, len(name_tokens))
        score = max(similarity(text, party.get("party_name")), overlap)
        scored.append((score, party.get("party_id")))
    scored.sort(reverse=True)
    if scored and scored[0][0] >= 0.65 and (len(scored) == 1 or scored[0][0] - scored[1][0] >= 0.04):
        return str(scored[0][1])
    return ""


def build_standard_records(invoices: list[dict], vouchers: list[dict], banks: list[dict], config: dict,
                           output_dir: str | Path) -> None:
    parties = invoices
    rows = []
    default = config.get("default_categories", {})
    category_rules = config.get("category_rules", [])
    reference_rules = config.get("reference_rules", [])
    flag_rules = config.get("flag_rules", [])
    aliases = config.get("party_aliases", [])
    amount_fields = config.get("amount_fields", {"sap": "gross_amount", "tally": "amount", "bank": "amount"})

    def amount_value(source: str, record: dict) -> float:
        field = amount_fields.get(source, "amount")
        value = record.get(field)
        if value is None:
            value = record.get("amount", 0.0)
        return float(value or 0.0)

    def category(source: str, text: str, fallback: str) -> str:
        for rule in category_rules:
            if _rule_matches(rule, source, text):
                return str(rule.get("category", fallback))
        return str(fallback or "Uncategorized")

    def reference(source: str, text: str, fallback: str = "") -> str:
        for rule in reference_rules:
            if rule.get("source", "*") not in {"*", source}:
                continue
            required = rule.get("contains", [])
            if not all(clean_text(x) in clean_text(text) for x in required):
                continue
            match = re.search(rule.get("pattern", "(?!)"), text, re.I)
            if match:
                template = str(rule.get("template", "{1}"))
                result = template
                for i, value in enumerate(match.groups(), start=1):
                    result = result.replace("{" + str(i) + "}", value or "")
                for name, value in match.groupdict().items():
                    result = result.replace("{" + name + "}", value or "")
                return result
        return fallback

    def flags_for(source: str, data: dict) -> str:
        output = []
        for rule in flag_rules:
            field = rule.get("field", "description")
            text = str(data.get(field, ""))
            if _rule_matches(rule, source, text):
                output.append(str(rule.get("flag", "needs_review")))
        return ";".join(sorted(set(output)))

    for inv in invoices:
        direction = "in" if inv["document_type"].lower() == "sales" else "out"
        fallback = default.get("sap_sales" if direction == "in" else "sap_purchase", "Revenue" if direction == "in" else "Purchase")
        payload = {"reference": inv.get("reference", ""), "party": inv.get("party_name", ""), "description": inv.get("party_name", "")}
        rows.append({"source": "sap", "source_id": inv["id"], "txn_date": inv.get("posting_date") or "",
            "party_id": inv.get("party_id") or "", "direction": direction, "amount": f"{amount_value('sap', inv):.2f}",
            "category": category("sap", f"{inv.get('document_type','')} {inv.get('party_name','')}", fallback),
            "reference": inv.get("reference") or "", "flags": flags_for("sap", payload)})

    for vou in vouchers:
        direction = vou.get("direction") or "out"
        fallback = default.get("tally_receipt" if direction == "in" else "tally_payment", "Receipt" if direction == "in" else "Payment")
        party_id = _find_party_id(vou.get("party", ""), parties, aliases)
        text = f"{vou.get('party','')} {vou.get('narration','')}"
        ref = reference("tally", text)
        if not ref:
            for inv in invoices:
                if reference_present(inv.get("reference"), text):
                    ref = inv.get("reference") or ""
                    break
        payload = {"reference": ref, "party": vou.get("party", ""), "narration": vou.get("narration", ""),
                   "description": vou.get("narration", "")}
        flags = set(filter(None, flags_for("tally", payload).split(";")))
        if not vou.get("direction"):
            flags.add("direction_ambiguous")
        rows.append({"source": "tally", "source_id": vou["id"], "txn_date": vou.get("date") or "",
            "party_id": party_id, "direction": direction, "amount": f"{amount_value('tally', vou):.2f}",
            "category": category("tally", text, fallback), "reference": ref,
            "flags": ";".join(sorted(flags))})

    for bank in banks:
        direction = bank.get("direction") or "out"
        fallback = default.get("bank_in" if direction == "in" else "bank_out", "Uncategorized")
        text = f"{bank.get('description','')} {bank.get('reference','')}"
        party_id = _find_party_id(text, parties, aliases)
        ref = reference("bank", text, bank.get("reference") or "")
        if not ref:
            # Use a known SAP reference when the bank narrative contains it.
            for inv in invoices:
                if reference_present(inv.get("reference"), text):
                    ref = inv.get("reference") or ""
                    break
        payload = {"reference": ref, "party": text, "description": bank.get("description", "")}
        flags = set(filter(None, flags_for("bank", payload).split(";")))
        if not bank.get("direction"):
            flags.add("direction_ambiguous")
        rows.append({"source": "bank", "source_id": bank["id"], "txn_date": bank.get("date") or "",
            "party_id": party_id, "direction": direction, "amount": f"{amount_value('bank', bank):.2f}",
            "category": category("bank", text, fallback), "reference": ref,
            "flags": ";".join(sorted(flags))})

    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    fields = ["source", "source_id", "txn_date", "party_id", "direction", "amount", "category", "reference", "flags"]
    with (out / "standard_records.csv").open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
