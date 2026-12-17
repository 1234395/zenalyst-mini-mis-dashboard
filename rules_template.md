# Optional deterministic rule configuration example

This file is a small **illustration**, not Zenalyst's missing `bonus/rules_sample.md` and not the hidden October rules. Replace it with the actual rules file from the data pack before testing the bonus.

```json
{
  "version": 1,
  "party_aliases": [
    {"alias": "GANESH PLUMBING SUPPLI", "party_id": "V20129"}
  ],
  "category_rules": [
    {"source": "*", "contains": ["plumbing"], "category": "Materials"}
  ],
  "reference_rules": [
    {"source": "bank", "contains": ["ganesh plumbing"], "pattern": "\\b(636)\\b", "template": "GPS/{1}/26-27"}
  ],
  "flag_rules": [],
  "amount_fields": {"sap": "gross_amount", "tally": "amount", "bank": "amount"},
  "default_categories": {
    "sap_sales": "Revenue",
    "sap_purchase": "Materials",
    "tally_receipt": "Receipt",
    "tally_payment": "Payment",
    "bank_in": "Uncategorized",
    "bank_out": "Uncategorized"
  },
  "ambiguities": []
}
```

It can be run without an API key because the compiler detects the fenced JSON and applies it deterministically:

```bash
./run --input demo_input --output demo_output --rules rules_template.md
```
