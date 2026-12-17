from decimal import Decimal
import tempfile
import unittest
from pathlib import Path

from mini_mis.engine import calculate_mis, load_input_folder, reconcile
from mini_mis.parsing import parse_date, parse_money
from mini_mis.rules import build_standard_records, compile_rules
from mini_mis.storage import connect, load_records, upsert_bank, upsert_invoices, upsert_vouchers

ROOT = Path(__file__).resolve().parents[1]


class ParsingTests(unittest.TestCase):
    def test_indian_amount_and_date_formats(self):
        self.assertEqual(parse_money('"16,11,944.26"'), Decimal('1611944.26'))
        self.assertEqual(parse_money('(590.00)'), Decimal('-590.00'))
        self.assertEqual(parse_date('21.05.2026').isoformat(), '2026-05-21')
        self.assertEqual(parse_date('04/07/2026').isoformat(), '2026-07-04')
        self.assertEqual(parse_date('2-Jul-26').isoformat(), '2026-07-02')


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / 'test.sqlite'
        self.invoices, self.vouchers, self.banks = load_input_folder(ROOT / 'demo_input')

    def tearDown(self):
        self.temp.cleanup()

    def test_idempotent_upsert_and_worked_example_links(self):
        with connect(self.db_path) as conn:
            for _ in range(2):
                upsert_invoices(conn, self.invoices)
                upsert_vouchers(conn, self.vouchers)
                upsert_bank(conn, self.banks)
            invoices, vouchers, banks = load_records(conn)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM invoices').fetchone()[0], 2)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM vouchers').fetchone()[0], 2)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM bank_lines').fetchone()[0], 2)

        links, context = reconcile(invoices, vouchers, banks)
        self.assertEqual(len(links), 4)
        self.assertEqual({x['match_type'] for x in links}, {'exact'})
        summary = calculate_mis(invoices, vouchers, banks, links, context)
        self.assertEqual(summary['2026-07']['net_cash_flow'], 1367892.90)
        self.assertEqual(summary['2026-07']['closing_bank_balance'], 32428694.35)

    def test_duplicate_voucher_is_not_used_as_second_match(self):
        duplicate = dict(self.vouchers[1])
        duplicate['id'] = 'RCT-0417-DUP'
        duplicate['raw'] = dict(duplicate.get('raw') or {})
        links, context = reconcile(self.invoices, self.vouchers + [duplicate], self.banks)
        sap_links = [x for x in links if x['left_source'] == 'sap']
        self.assertEqual(sum(x['left_id'] == '9000045131' for x in sap_links), 1)

    def test_combined_tally_voucher_links_multiple_invoices(self):
        invoices = [
            {"id": "INV-A", "posting_date": "2026-07-01", "document_type": "Sales", "party_id": "C1",
             "party_name": "Acme Customer", "reference": "INV-101", "net_amount": 1000.0, "gst_amount": 100.0,
             "gross_amount": 1100.0, "due_date": "2026-07-31"},
            {"id": "INV-B", "posting_date": "2026-07-02", "document_type": "Sales", "party_id": "C1",
             "party_name": "Acme Customer", "reference": "INV-102", "net_amount": 2000.0, "gst_amount": 200.0,
             "gross_amount": 2200.0, "due_date": "2026-07-31"},
        ]
        vouchers = [{"id": "RCT-COMB", "date": "2026-07-05", "voucher_type": "Receipt", "party": "Acme Customer",
                     "narration": "Received against INV-101 and INV-102", "debit": 3240.0, "credit": 0.0,
                     "direction": "in", "amount": 3240.0}]
        banks = [{"id": "BANK-COMB", "date": "2026-07-06", "value_date": "2026-07-06",
                  "description": "RTGS CR ACME CUSTOMER INV-101 INV-102", "reference": "REF-COMB",
                  "debit": 0.0, "credit": 3240.0, "balance": 50000.0, "direction": "in", "amount": 3240.0,
                  "input_order": 0}]
        links, context = reconcile(invoices, vouchers, banks)
        sap_links = [x for x in links if x['left_source'] == 'sap']
        self.assertEqual({x['left_id'] for x in sap_links}, {'INV-A', 'INV-B'})
        self.assertTrue(any(x['left_source'] == 'tally' and x['right_source'] == 'bank' for x in links))

    def test_explicit_part_payment_is_linked_not_amount_mismatch(self):
        invoice = {"id": "INV-PART", "posting_date": "2026-07-01", "document_type": "Sales", "party_id": "C1",
                   "party_name": "Acme Customer", "reference": "INV-2231", "net_amount": 1000.0,
                   "gst_amount": 100.0, "gross_amount": 1100.0, "due_date": "2026-07-31"}
        voucher = {"id": "RCT-PART", "date": "2026-07-05", "voucher_type": "Receipt", "party": "Acme Customer",
                   "narration": "NEFT against INV-2231 PART", "debit": 550.0, "credit": 0.0,
                   "direction": "in", "amount": 550.0}
        bank = {"id": "BANK-PART", "date": "2026-07-06", "value_date": "2026-07-06",
                "description": "NEFT CR ACME CUSTOMER INV-2231", "reference": "REF-PART",
                "debit": 0.0, "credit": 550.0, "balance": 50000.0, "direction": "in", "amount": 550.0,
                "input_order": 0}
        links, context = reconcile([invoice], [voucher], [bank])
        self.assertTrue(any(x['left_source'] == 'sap' and x['right_id'] == 'RCT-PART' for x in links))
        self.assertNotIn(('sap', 'INV-PART'), context['amount_mismatch'])

    def test_compiled_rules_produce_standard_records(self):
        output = Path(self.temp.name) / 'rule_output'
        config = compile_rules(ROOT / 'rules_template.md', output)
        build_standard_records(self.invoices, self.vouchers, self.banks, config, output)
        path = output / 'standard_records.csv'
        self.assertTrue(path.exists())
        import csv
        with path.open(encoding='utf-8', newline='') as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), len(self.invoices) + len(self.vouchers) + len(self.banks))
        tally_party_ids = {r['source_id']: r['party_id'] for r in rows if r['source'] == 'tally'}
        self.assertEqual(tally_party_ids['PMT-1791'], 'V20104')
        self.assertEqual(tally_party_ids['RCT-0417'], 'C10061')

    def test_equal_fuzzy_candidates_are_exported_for_review(self):
        base = {"posting_date": "2026-07-01", "document_type": "Sales", "party_id": "C1",
                "party_name": "Acme Customer", "reference": "", "net_amount": 1000.0,
                "gst_amount": 100.0, "gross_amount": 1100.0, "due_date": "2026-07-31"}
        invoices = [dict(base, id="INV-X"), dict(base, id="INV-Y")]
        vouchers = [{"id": "RCT-AMB", "date": "2026-07-05", "voucher_type": "Receipt",
                     "party": "Acme Customer", "narration": "Receipt from Acme Customer", "debit": 1100.0,
                     "credit": 0.0, "direction": "in", "amount": 1100.0}]
        links, context = reconcile(invoices, vouchers, [])
        self.assertTrue(any(x['match_type'] == 'review' for x in links))
        self.assertIn(('tally', 'RCT-AMB'), context['review'])


if __name__ == '__main__':
    unittest.main()
