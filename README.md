# Freelance Hours Offline

Offline time tracking and invoicing for freelancers and consultants - no
account, no cloud, no subscription. Your client list, rates and work history
stay in a local SQLite database on your own machine.

**Developer: Zeraig Amine** · Python 3, standard library only · MIT license

## Why

Cloud time trackers keep your rates and client list on someone else's server
and lock invoicing behind a subscription. This tool does the whole loop
locally: track hours, turn unbilled hours into an invoice, record payments,
and see what is outstanding or overdue. An entry that has been invoiced can
never be billed twice.

## Features

- Clients and projects with per-project hourly rates and currencies
  (a project inherits the client's rate unless you override it)
- One start/stop timer (a second running timer is refused), plus manual
  logging in minutes or decimal hours, billable or non-billable
- Invoicing from unbilled billable entries, with optional date range,
  per-entry rounding up to 6/15/30 minutes, tax percent and due days
- Mixed-currency entries are refused instead of converted with an invented
  exchange rate - invoice one currency at a time
- Partial payments with overpayment protection, invoice balances,
  open/overdue/paid states
- Report: unbilled hours and value, outstanding, overdue and collected
  totals per currency, hours per project
- Printable HTML invoice (all text HTML-escaped)
- CSV import (all-or-nothing, errors carry the line number) and CSV/JSON
  export that refuses to overwrite an existing file
- Money is integer cents with `Decimal` parsing - no float money

## Quick start

```bash
python freelance_hours.py --db mine.db add-client "Acme Studio" --rate 60 --currency USD
python freelance_hours.py --db mine.db add-project "Acme Studio" "Website redesign"
python freelance_hours.py --db mine.db start "Website redesign" --note "Homepage"
python freelance_hours.py --db mine.db stop
python freelance_hours.py --db mine.db log "Website redesign" --hours 1.5 --date 2026-12-21
python freelance_hours.py --db mine.db invoice "Acme Studio" --rounding 15 --out invoice.html
python freelance_hours.py --db mine.db pay 1 120
python freelance_hours.py --db mine.db report
```

## Example run (real output)

Using the bundled `examples/time.csv` (4 entries, one non-billable):

```text
$ python freelance_hours.py --db demo.db import examples/time.csv
Imported 4 entries from examples/time.csv
$ python freelance_hours.py --db demo.db report --as-of 2026-12-27
Report as of 2026-12-27 (0 invoices)
Unbilled: 4.70 h (282 min) = 282.00 USD
Outstanding: none
Overdue: none
Collected: none
Acme Studio/Website redesign: 5.03 h (302 min) total, 4.70 h (282 min) billable
$ python freelance_hours.py --db demo.db invoice "Acme Studio" --rounding 15 --date 2026-12-27 --out invoice.html
Invoice INV-2026-0001 (id 1) for Acme Studio: 3 entries, total 300.00 USD, due 2027-01-26
Printable invoice written to invoice.html
$ python freelance_hours.py --db demo.db pay 1 120
Payment recorded on INV-2026-0001: paid 120.00 USD, balance 180.00 USD
```

The 37-minute entry rounds up to 45 minutes at `--rounding 15`, so the three
billable entries bill exactly 5.00 h x 60 USD = 300.00 USD.

## CSV import format

Required columns: `client,project,date,minutes`. Optional: `note`,
`billable` (1/0), `rate`, `currency`. Unknown clients and projects are
created; one bad line rejects the whole file with its line number.

## Tests

```bash
python -m unittest discover -s tests -v
```

30 tests, all passing: money/currency/date parsing, rate inheritance,
ambiguous project names, timer rules, rounding and billing math, invoice
marking (no double billing), mixed-currency refusal, partial payments,
overpayment refusal, report totals, all-or-nothing import, export
overwrite protection and HTML escaping.

## Limits

- One timer at a time, by design; no automatic activity tracking
- No currency conversion, no online payments, no email sending
- Invoices are printable HTML, not PDF; print to PDF from your browser
- This is a tracking tool, not tax or legal advice
