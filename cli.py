from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .engine import (build_exceptions, calculate_mis, load_input_folder, reconcile, write_outputs)
from .rules import build_standard_records, compile_rules
from .storage import connect, load_records, refresh_parties, replace_links, upsert_bank, upsert_invoices, upsert_vouchers


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1].startswith("--"):
        sys.argv.insert(1, "run")
    parser = argparse.ArgumentParser(description="Zenalyst Mini MIS: SAP + Tally + bank reconciliation")
    sub = parser.add_subparsers(dest="command")
    run_parser = sub.add_parser("run", help="Ingest, reconcile and produce MIS outputs")
    run_parser.add_argument("--input", required=True, help="Folder containing the three source CSVs")
    run_parser.add_argument("--output", required=True, help="Folder for matches.csv, exceptions.csv and MIS JSON")
    run_parser.add_argument("--db", default=None, help="SQLite database path (default: <output>/mini_mis.sqlite)")
    run_parser.add_argument("--rules", default=None, help="Optional natural-language rules file for the bonus engine")
    args = parser.parse_args()
    if args.command != "run":
        parser.print_help()
        return

    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    db_path = args.db or str(output / "mini_mis.sqlite")
    incoming = load_input_folder(args.input)
    with connect(db_path) as conn:
        upsert_invoices(conn, incoming[0])
        upsert_vouchers(conn, incoming[1])
        upsert_bank(conn, incoming[2])
        refresh_parties(conn)
        invoices, vouchers, banks = load_records(conn)
        links, context = reconcile(invoices, vouchers, banks)
        replace_links(conn, links)
        exceptions = build_exceptions(invoices, vouchers, banks, links, context)
        summary = calculate_mis(invoices, vouchers, banks, links, context)
        conn.commit()

    write_outputs(output, links, exceptions, summary)
    if args.rules:
        config = compile_rules(args.rules, output)
        build_standard_records(invoices, vouchers, banks, config, output)
    print(f"Loaded {len(invoices)} invoices, {len(vouchers)} vouchers and {len(banks)} bank lines")
    print(f"Wrote {len(links)} links, {len(exceptions)} exceptions and {len(summary)} monthly MIS summaries to {output}")
    if args.rules:
        print("Wrote standard_records.csv and compiled_rules.json")


if __name__ == "__main__":
    main()
