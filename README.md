# Zenalyst Mini MIS Dashboard

A runnable Python/SQLite implementation of the take-home assignment. It ingests SAP invoices, Tally vouchers and a bank statement, attempts explainable reconciliation, writes the three scored output files, and provides a Streamlit dashboard.

> **Input-pack status:** This project was created from the assignment brief. The actual `sap_invoices.csv`, `tally_vouchers.csv`, `bank_statement.csv`, `README` from the data pack and `answer_key_july/` were not included with the brief supplied here. Therefore, no real July–September results or July answer-key validation are claimed. Run it against the supplied data pack and calibrate the assumptions below before submission.

## 1. Requirements

- Python 3.10+
- CSV input folder containing exactly these filenames:
  - `sap_invoices.csv`
  - `tally_vouchers.csv`
  - `bank_statement.csv`
- Install dependencies:

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\\Scripts\\activate
pip install -r requirements.txt
```

## 2. Run the pipeline

From this project folder:

```bash
./run --input /path/to/data_pack --output ./output
```

Windows PowerShell:

```powershell
python -m mini_mis.cli run --input C:\\path\\to\\data_pack --output .\\output
```

The command creates/updates `output/mini_mis.sqlite` and writes:

- `matches.csv`
- `exceptions.csv`
- `mis_summary.json`

Run it again with the same input to verify that the SQLite source tables do not accumulate duplicate IDs. Source records are upserted by their declared ID, and links are regenerated on each run.
A small **synthetic smoke-test fixture** copied from the assignment's worked examples is included in `demo_input/`. It is not the full scoring data pack. Try it with:

```bash
./run --input demo_input --output /tmp/zenalyst-demo-output
python -m unittest discover -s tests -v
```

The tests cover date/amount parsing, idempotent imports, the two worked-example payment chains, combined vouchers, explicit part payments, duplicate handling, ambiguous review candidates and deterministic rule application.

## 3. Dashboard

```bash
streamlit run app.py
```

Enter the output folder in the sidebar (default: `output`). The dashboard reads `mis_summary.json`, `exceptions.csv` and `matches.csv` directly. It does not independently calculate the headline KPIs, so displayed figures and delivered JSON stay aligned.

## 4. Database design

SQLite tables:

| Table | Grain / key | Purpose |
|---|---|---|
| `invoices` | One SAP invoice; `document_no` PK | Posting date, document type, party, reference and net/GST/gross amounts |
| `vouchers` | One Tally voucher; `voucher_no` PK | Voucher type, party/narration, debit/credit and normalized direction/amount |
| `bank_lines` | One bank movement; `txn_id` PK | Transaction/value dates, description, debit/credit, balance and input order |
| `parties` | One known SAP party | Canonical party directory for later alias resolution |
| `links` | One source-to-source edge | Match type, confidence, reason and payment-group ID |

Indexes cover invoice posting date, voucher date, bank date and both link endpoints. Raw input rows are retained as JSON for traceability. In a production deployment, I would add `import_batches`, `rule_versions`, `match_evidence`, `allocations` and tenant-scoped keys rather than storing only one client's working set in one database.

## 5. Matching strategy

The matching engine is deterministic and does not use an LLM for core reconciliation.

1. **SAP → Tally, explicit reference:** invoice reference is searched in voucher narration and ledger. Direction must agree (sales/receipt or purchase/payment); an implausibly large amount difference is flagged rather than silently linked.
2. **SAP → Tally, fuzzy single match:** party-name similarity, plausible gross-to-cash amount difference, and a date window must agree. Amount alone is never sufficient.
3. **Combined voucher:** a bounded subset-sum search looks for a unique combination of same-party invoices whose gross values explain one voucher, allowing a TDS tolerance. Multiple possible combinations are sent to review.
4. **Tally → bank, direct:** direction, exact amount, settlement date and description/party/reference evidence are considered.
5. **Combined bank settlement / split bank movement:** bounded subset-sum passes look for unique combinations of vouchers or bank lines. Non-unique combinations are flagged for review.

Every accepted edge carries the rule explanation, match type and confidence. `match_id` groups the SAP→Tally and Tally→bank chain for a payment. A shared bank line can appear in separate payment groups when it aggregates separate Tally receipts, as in the assignment's worked example.

### Important assumptions to validate against the supplied README and July key

- Dates are parsed day-first for slash-separated values, plus the common dotted and `DD-Mon-YY` formats in the brief.
- Tally `Debit` is money in; Tally `Credit` is money out. Bank `Credit` is money in; bank `Debit` is money out.
- Invoice matching uses gross invoice value and allows up to 10% of net value as a candidate TDS window. This is a *candidate gate*, not sufficient match evidence. Actual customer/vendor TDS rates should be learned or configured from the pack's patterns once inspected.
- The current engine matches direct explicit references, single fuzzy matches and unique combined subsets. It does not yet model arbitrary partial-payment allocation with a ledger-grade allocation table; explicit-reference part payments can be linked, but non-referenced instalments may remain unmatched/review.
- For receivable/payable aging, cash from linked Tally vouchers is allocated proportionally when one voucher settles multiple invoices. When cash is within the configured TDS tolerance of gross, the small difference is treated as TDS settlement and the invoice is considered settled. Confirm this convention against `answer_key_july/` before trusting the balance.
- Outstanding invoices are not emitted as exceptions merely because they remain unpaid. Bank lines without a Tally link by month-end are counted as unreconciled. Non-SAP expenses (salary, rent, GST, loan) are valid when booked in Tally and linked to the bank.
- `unreconciled_count` and `unreconciled_amount` are cumulative through each month-end; revenue, expenses, net cash flow and top vendors are monthly. Closing balance is the balance on the last bank row by transaction date and input order.
- Top vendors are ranked by SAP purchase net amount posted in the month.

These are explicit starter assumptions, not claims about conventions hidden in the unavailable data-pack README. The July answer key should drive final calibration.

## 6. Exception policy

- `unmatched`: bank movement has no Tally partner; old Tally entries with neither SAP nor bank partner are also surfaced for follow-up.
- `duplicate`: duplicate Tally fingerprint (date, direction, amount, normalized party and narration) with a canonical voucher reference in the note.
- `amount_mismatch`: explicit reference exists, but the voucher amount is outside the defined gross-to-cash tolerance.
- `needs_review`: multiple plausible candidates or more than one subset combination explains a payment.

The system intentionally avoids flagging unpaid SAP invoices as exceptions. Review classifications should be calibrated with the answer-key conventions to prevent valid non-SAP entries from becoming false positives.

## 7. Optional natural-language rule engine

The `--rules` option compiles a Markdown rule file once into deterministic JSON, displays the compiled rules in `compiled_rules.json`, then applies the configuration to all source rows to produce `standard_records.csv`.

```bash
export OPENAI_API_KEY="..."   # or ZENALYST_API_KEY
./run --input /path/to/data_pack --output ./output --rules /path/to/rules_sample.md
```

Set `ZENALYST_RULE_MODEL` to override the default compiler model. After the rules are compiled, applying them row-by-row is deterministic and does not make an LLM call per transaction. A reviewed JSON configuration can also be embedded in the Markdown file in a fenced ` ```json ` block, which skips the API call. Ambiguities are preserved in the compiled config rather than intentionally guessed.

The rule engine supports explicit party aliases, keyword-based categories, regex-based references, configurable amount fields and deterministic flags. It also performs conservative party-ID resolution from SAP party names. `rules_template.md` is only a small illustration based on the brief's Ganesh Plumbing example; it is not a substitute for the missing data-pack rules. This is a foundation for the bonus, not a claim of passing unseen rule files: test its compiled JSON against the supplied July standard-record key and expand the schema for any additional rule forms.

## 8. Validation checklist before submission

1. Read the provided data-pack README and confirm the bank balance/opening-balance conventions, date field conventions and all output-file semantics.
2. Run the command and inspect row counts, duplicate IDs and parse failures.
3. Compare `matches.csv`, `exceptions.csv` and every July MIS field to the July answer key. Optimize precision first: an incorrect match loses as much F1 credit as a missed match, while `review` is safer than an unsupported guess.
4. Add regression tests for every discovered pattern: split receipt, combined voucher, combined bank line, part payment, TDS rate by supplier/customer, duplicate voucher, charges, missing reference, journal adjustment and unmatched bank movement.
5. Run the same command for July–September and verify October works without month-specific code or hard-coded IDs.
6. Record a short demo showing one CLI run, the CSV/JSON outputs and the month-filtered dashboard.

## 9. Scaling to 50 clients × 10 lakh transactions/month

For that scale I would move from SQLite to Postgres with tenant-scoped composite keys and partitioned transaction tables by tenant/month. Ingestion would be batch/COPY based and idempotent via `(tenant_id, source, external_id, source_version)`. Matching would use indexed candidate generation (reference hash, party key, amount buckets and date ranges), then score only a small candidate set; subset search would run on bounded candidate groups. A queue would isolate client/month jobs, while immutable import batches and rule versions preserve reproducibility. I would add allocation and evidence tables, explainable audit trails, metrics for precision/recall/review rate, and row-level tenant isolation. Dashboard aggregates would be materialized per tenant/month rather than recomputed from raw transactions.

## 10. Known limitations

This is a first-pass implementation built from the written brief only. In particular, it needs calibration on the real CSV pack: aliases, TDS rates, split/combined allocation rules, amount-mismatch conventions, and the expected treatment of valid non-SAP Tally journals. Do not represent the generated figures as validated until the July key matches.
