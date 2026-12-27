#!/usr/bin/env python3
"""Freelance Hours Offline - time tracking and invoicing without an account.

Track billable hours per client and project in a local SQLite database,
run a single start/stop timer, then turn unbilled hours into an invoice
that can never bill the same entry twice. No cloud, no account, no
network: your client list and rates stay on your own machine.

Developer: Zeraig Amine
License: MIT
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import math
import sqlite3
import sys
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

__version__ = "1.0.0"
DEVELOPER = "Zeraig Amine"
ROUNDING_CHOICES = (0, 6, 15, 30)


class FreelanceError(Exception):
    """A user-facing error with a clear message."""


# --------------------------------------------------------------------------
# Money and parsing helpers (integer cents, never float money)
# --------------------------------------------------------------------------

def parse_money(text: str, field: str = "amount") -> int:
    """Parse a decimal amount like '49.99' into integer cents."""
    try:
        value = Decimal(str(text).strip())
    except (InvalidOperation, AttributeError):
        raise FreelanceError(f"Invalid {field}: {text!r} (expected e.g. 49.99)")
    if value < 0:
        raise FreelanceError(f"{field} must not be negative: {text!r}")
    cents = (value * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return int(cents)


def fmt_money(cents: int, currency: str = "") -> str:
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    text = f"{sign}{cents // 100:,}.{cents % 100:02d}"
    return f"{text} {currency}".strip()


def parse_date(text: str, field: str = "date") -> date:
    try:
        return date.fromisoformat(str(text).strip())
    except ValueError:
        raise FreelanceError(f"Invalid {field}: {text!r} (expected YYYY-MM-DD)")


def parse_datetime(text: str, field: str = "time") -> datetime:
    cleaned = str(text).strip().replace(" ", "T", 1)
    try:
        return datetime.fromisoformat(cleaned)
    except ValueError:
        raise FreelanceError(
            f"Invalid {field}: {text!r} (expected YYYY-MM-DDTHH:MM)"
        )


def parse_currency(text: str) -> str:
    code = str(text).strip().upper()
    if len(code) != 3 or not code.isalpha():
        raise FreelanceError(f"Invalid currency code: {text!r} (expected e.g. USD)")
    return code


def rounded_minutes(minutes: int, increment: int) -> int:
    """Round minutes up to the billing increment (0 = exact)."""
    if increment == 0:
        return minutes
    return int(math.ceil(minutes / increment)) * increment


def entry_amount_cents(minutes: int, rate_cents: int, increment: int = 0) -> int:
    """Amount for an entry: rounded minutes / 60 * hourly rate, half-up."""
    billed = rounded_minutes(minutes, increment)
    amount = (Decimal(billed) * Decimal(rate_cents) / Decimal(60)).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP
    )
    return int(amount)


def fmt_hours(minutes: int) -> str:
    return f"{minutes / 60:.2f} h ({minutes} min)"


# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS clients (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    email TEXT NOT NULL DEFAULT '',
    rate_cents INTEGER NOT NULL DEFAULT 0,
    currency TEXT NOT NULL DEFAULT 'USD'
);
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY,
    client_id INTEGER NOT NULL REFERENCES clients(id),
    name TEXT NOT NULL COLLATE NOCASE,
    rate_cents INTEGER NOT NULL,
    currency TEXT NOT NULL,
    UNIQUE(client_id, name)
);
CREATE TABLE IF NOT EXISTS entries (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL REFERENCES projects(id),
    day TEXT NOT NULL,
    minutes INTEGER NOT NULL CHECK (minutes > 0),
    note TEXT NOT NULL DEFAULT '',
    billable INTEGER NOT NULL DEFAULT 1,
    invoice_id INTEGER REFERENCES invoices(id)
);
CREATE TABLE IF NOT EXISTS timer (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    project_id INTEGER NOT NULL REFERENCES projects(id),
    started_at TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS invoices (
    id INTEGER PRIMARY KEY,
    number TEXT NOT NULL UNIQUE,
    client_id INTEGER NOT NULL REFERENCES clients(id),
    issued TEXT NOT NULL,
    due TEXT NOT NULL,
    currency TEXT NOT NULL,
    subtotal_cents INTEGER NOT NULL,
    tax_percent TEXT NOT NULL DEFAULT '0',
    tax_cents INTEGER NOT NULL DEFAULT 0,
    total_cents INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY,
    invoice_id INTEGER NOT NULL REFERENCES invoices(id),
    day TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0)
);
"""


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn


def get_client(conn: sqlite3.Connection, name: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM clients WHERE name = ? COLLATE NOCASE", (name,)
    ).fetchone()
    if row is None:
        raise FreelanceError(f"Unknown client: {name!r} (add it with add-client)")
    return row


def get_project(conn: sqlite3.Connection, ref: str) -> sqlite3.Row:
    """Resolve 'Project' or 'Client/Project' to a project row."""
    if "/" in ref:
        client_name, project_name = ref.split("/", 1)
        client = get_client(conn, client_name.strip())
        rows = conn.execute(
            "SELECT p.*, c.name AS client_name FROM projects p "
            "JOIN clients c ON c.id = p.client_id "
            "WHERE p.client_id = ? AND p.name = ? COLLATE NOCASE",
            (client["id"], project_name.strip()),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT p.*, c.name AS client_name FROM projects p "
            "JOIN clients c ON c.id = p.client_id "
            "WHERE p.name = ? COLLATE NOCASE",
            (ref.strip(),),
        ).fetchall()
    if not rows:
        raise FreelanceError(f"Unknown project: {ref!r} (add it with add-project)")
    if len(rows) > 1:
        names = ", ".join(f"{r['client_name']}/{r['name']}" for r in rows)
        raise FreelanceError(f"Ambiguous project {ref!r}; use one of: {names}")
    return rows[0]


# --------------------------------------------------------------------------
# Core operations
# --------------------------------------------------------------------------

def add_client(conn, name, email="", rate_cents=0, currency="USD"):
    name = name.strip()
    if not name:
        raise FreelanceError("Client name must not be empty")
    try:
        cur = conn.execute(
            "INSERT INTO clients (name, email, rate_cents, currency) VALUES (?,?,?,?)",
            (name, email.strip(), rate_cents, currency),
        )
    except sqlite3.IntegrityError:
        raise FreelanceError(f"Client already exists: {name!r}")
    conn.commit()
    return cur.lastrowid


def add_project(conn, client_name, name, rate_cents=None, currency=None):
    client = get_client(conn, client_name)
    name = name.strip()
    if not name:
        raise FreelanceError("Project name must not be empty")
    rate = client["rate_cents"] if rate_cents is None else rate_cents
    cur_code = client["currency"] if currency is None else currency
    try:
        cur = conn.execute(
            "INSERT INTO projects (client_id, name, rate_cents, currency) "
            "VALUES (?,?,?,?)",
            (client["id"], name, rate, cur_code),
        )
    except sqlite3.IntegrityError:
        raise FreelanceError(
            f"Project already exists for {client['name']}: {name!r}"
        )
    conn.commit()
    return cur.lastrowid


def log_entry(conn, project_ref, minutes, day=None, note="", billable=True):
    if minutes <= 0:
        raise FreelanceError("Minutes must be positive")
    project = get_project(conn, project_ref)
    day = day or date.today()
    cur = conn.execute(
        "INSERT INTO entries (project_id, day, minutes, note, billable) "
        "VALUES (?,?,?,?,?)",
        (project["id"], day.isoformat(), int(minutes), note.strip(),
         1 if billable else 0),
    )
    conn.commit()
    return cur.lastrowid


def start_timer(conn, project_ref, note="", at=None):
    running = conn.execute("SELECT * FROM timer WHERE id = 1").fetchone()
    if running is not None:
        raise FreelanceError(
            "A timer is already running; stop it first (see: status)"
        )
    project = get_project(conn, project_ref)
    started = at or datetime.now().replace(microsecond=0)
    conn.execute(
        "INSERT INTO timer (id, project_id, started_at, note) VALUES (1,?,?,?)",
        (project["id"], started.isoformat(timespec="seconds"), note.strip()),
    )
    conn.commit()
    return project, started


def timer_status(conn, at=None):
    row = conn.execute(
        "SELECT t.*, p.name AS project_name, c.name AS client_name "
        "FROM timer t JOIN projects p ON p.id = t.project_id "
        "JOIN clients c ON c.id = p.client_id WHERE t.id = 1"
    ).fetchone()
    if row is None:
        return None
    started = datetime.fromisoformat(row["started_at"])
    now = at or datetime.now().replace(microsecond=0)
    elapsed = int((now - started).total_seconds())
    return row, started, max(elapsed, 0)


def stop_timer(conn, at=None, billable=True):
    status = timer_status(conn, at=at)
    if status is None:
        raise FreelanceError("No timer is running")
    row, started, elapsed_seconds = status
    if elapsed_seconds <= 0:
        raise FreelanceError("Stop time must be after the start time")
    minutes = max(1, math.ceil(elapsed_seconds / 60))
    entry_id = log_entry(
        conn,
        f"{row['client_name']}/{row['project_name']}",
        minutes,
        day=started.date(),
        note=row["note"],
        billable=billable,
    )
    conn.execute("DELETE FROM timer WHERE id = 1")
    conn.commit()
    return entry_id, minutes, row


def unbilled_entries(conn, client_id, project_id=None, date_from=None, date_to=None):
    sql = (
        "SELECT e.*, p.name AS project_name, p.rate_cents, p.currency "
        "FROM entries e JOIN projects p ON p.id = e.project_id "
        "WHERE p.client_id = ? AND e.billable = 1 AND e.invoice_id IS NULL"
    )
    params = [client_id]
    if project_id is not None:
        sql += " AND e.project_id = ?"
        params.append(project_id)
    if date_from is not None:
        sql += " AND e.day >= ?"
        params.append(date_from.isoformat())
    if date_to is not None:
        sql += " AND e.day <= ?"
        params.append(date_to.isoformat())
    sql += " ORDER BY e.day, e.id"
    return conn.execute(sql, params).fetchall()


def create_invoice(conn, client_name, project_ref=None, date_from=None,
                   date_to=None, rounding=0, tax_percent=Decimal("0"),
                   due_days=30, issued=None):
    """Create an invoice from unbilled billable entries; marks them billed.

    Entries in more than one currency are refused rather than converted
    with an invented exchange rate - invoice one currency at a time.
    """
    if rounding not in ROUNDING_CHOICES:
        raise FreelanceError(f"Rounding must be one of {ROUNDING_CHOICES} minutes")
    if tax_percent < 0:
        raise FreelanceError("Tax percent must not be negative")
    if due_days < 0:
        raise FreelanceError("Due days must not be negative")
    client = get_client(conn, client_name)
    project_id = None
    if project_ref:
        project = get_project(conn, project_ref)
        if project["client_id"] != client["id"]:
            raise FreelanceError(
                f"Project {project_ref!r} does not belong to {client['name']}"
            )
        project_id = project["id"]
    entries = unbilled_entries(conn, client["id"], project_id, date_from, date_to)
    if not entries:
        raise FreelanceError(f"No unbilled billable entries for {client['name']}")
    currencies = sorted({e["currency"] for e in entries})
    if len(currencies) > 1:
        raise FreelanceError(
            "Unbilled entries use several currencies ("
            + ", ".join(currencies)
            + "); invoice one project/currency at a time - no exchange rate "
            "is invented here"
        )
    currency = currencies[0]
    lines = []
    subtotal = 0
    for e in entries:
        amount = entry_amount_cents(e["minutes"], e["rate_cents"], rounding)
        subtotal += amount
        lines.append((e, rounded_minutes(e["minutes"], rounding), amount))
    tax_cents = int(
        (Decimal(subtotal) * tax_percent / Decimal(100)).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        )
    )
    issued = issued or date.today()
    due = issued + timedelta(days=due_days)
    count = conn.execute("SELECT COUNT(*) AS n FROM invoices").fetchone()["n"]
    number = f"INV-{issued.year}-{count + 1:04d}"
    with conn:
        cur = conn.execute(
            "INSERT INTO invoices (number, client_id, issued, due, currency, "
            "subtotal_cents, tax_percent, tax_cents, total_cents) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (number, client["id"], issued.isoformat(), due.isoformat(), currency,
             subtotal, str(tax_percent), tax_cents, subtotal + tax_cents),
        )
        invoice_id = cur.lastrowid
        conn.executemany(
            "UPDATE entries SET invoice_id = ? WHERE id = ?",
            [(invoice_id, e["id"]) for e, _, _ in lines],
        )
    invoice = conn.execute(
        "SELECT * FROM invoices WHERE id = ?", (invoice_id,)
    ).fetchone()
    return invoice, lines


def invoice_balance(conn, invoice_id):
    invoice = conn.execute(
        "SELECT * FROM invoices WHERE id = ?", (invoice_id,)
    ).fetchone()
    if invoice is None:
        raise FreelanceError(f"Unknown invoice id: {invoice_id}")
    paid = conn.execute(
        "SELECT COALESCE(SUM(amount_cents),0) AS s FROM payments "
        "WHERE invoice_id = ?",
        (invoice_id,),
    ).fetchone()["s"]
    return invoice, paid, invoice["total_cents"] - paid


def record_payment(conn, invoice_id, amount_cents, day=None):
    if amount_cents <= 0:
        raise FreelanceError("Payment amount must be positive")
    invoice, paid, balance = invoice_balance(conn, invoice_id)
    if balance <= 0:
        raise FreelanceError(f"Invoice {invoice['number']} is already paid")
    if amount_cents > balance:
        raise FreelanceError(
            f"Payment {fmt_money(amount_cents, invoice['currency'])} exceeds "
            f"the balance {fmt_money(balance, invoice['currency'])}"
        )
    conn.execute(
        "INSERT INTO payments (invoice_id, day, amount_cents) VALUES (?,?,?)",
        (invoice_id, (day or date.today()).isoformat(), amount_cents),
    )
    conn.commit()
    return invoice_balance(conn, invoice_id)


def report(conn, as_of=None):
    as_of = as_of or date.today()
    unbilled = conn.execute(
        "SELECT p.currency, SUM(e.minutes) AS minutes, "
        "SUM(e.minutes * p.rate_cents) AS minute_cents "
        "FROM entries e JOIN projects p ON p.id = e.project_id "
        "WHERE e.billable = 1 AND e.invoice_id IS NULL GROUP BY p.currency"
    ).fetchall()
    unbilled_totals = {}
    for row in unbilled:
        amount = int(
            (Decimal(row["minute_cents"]) / Decimal(60)).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )
        unbilled_totals[row["currency"]] = (row["minutes"], amount)
    invoices = conn.execute(
        "SELECT i.*, c.name AS client_name, "
        "COALESCE((SELECT SUM(amount_cents) FROM payments "
        "WHERE invoice_id = i.id),0) AS paid "
        "FROM invoices i JOIN clients c ON c.id = i.client_id ORDER BY i.id"
    ).fetchall()
    outstanding, overdue, collected = {}, {}, {}
    for inv in invoices:
        balance = inv["total_cents"] - inv["paid"]
        if inv["paid"]:
            collected[inv["currency"]] = collected.get(inv["currency"], 0) + inv["paid"]
        if balance > 0:
            outstanding[inv["currency"]] = (
                outstanding.get(inv["currency"], 0) + balance
            )
            if parse_date(inv["due"]) < as_of:
                overdue[inv["currency"]] = overdue.get(inv["currency"], 0) + balance
    by_project = conn.execute(
        "SELECT c.name AS client_name, p.name AS project_name, p.currency, "
        "SUM(e.minutes) AS minutes, "
        "SUM(CASE WHEN e.billable=1 THEN e.minutes ELSE 0 END) AS billable_minutes "
        "FROM entries e JOIN projects p ON p.id = e.project_id "
        "JOIN clients c ON c.id = p.client_id "
        "GROUP BY p.id ORDER BY c.name, p.name"
    ).fetchall()
    return {
        "as_of": as_of,
        "unbilled": unbilled_totals,
        "outstanding": outstanding,
        "overdue": overdue,
        "collected": collected,
        "by_project": by_project,
        "invoice_count": len(invoices),
    }


# --------------------------------------------------------------------------
# Import / export
# --------------------------------------------------------------------------

IMPORT_COLUMNS = ("client", "project", "date", "minutes")


def import_csv(conn, path):
    """Import time entries; all-or-nothing, errors carry the line number."""
    path = Path(path)
    if not path.is_file():
        raise FreelanceError(f"File not found: {path}")
    with path.open(newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        if reader.fieldnames is None:
            raise FreelanceError("CSV file is empty")
        fields = [f.strip().lower() for f in reader.fieldnames]
        missing = [c for c in IMPORT_COLUMNS if c not in fields]
        if missing:
            raise FreelanceError(
                "CSV is missing column(s): " + ", ".join(missing)
                + f" (required: {', '.join(IMPORT_COLUMNS)})"
            )
        rows = list(reader)
    parsed = []
    for index, raw in enumerate(rows, start=2):
        row = {(k or "").strip().lower(): (v or "").strip() for k, v in raw.items()}
        try:
            if not row["client"] or not row["project"]:
                raise FreelanceError("client and project must not be empty")
            day = parse_date(row["date"])
            minutes = int(row["minutes"])
            if minutes <= 0:
                raise FreelanceError("minutes must be positive")
            billable = row.get("billable", "1").lower() not in (
                "0", "no", "false", "n",
            )
            rate = parse_money(row["rate"], "rate") if row.get("rate") else None
            currency = parse_currency(row["currency"]) if row.get("currency") else None
        except (FreelanceError, ValueError) as exc:
            raise FreelanceError(f"Line {index}: {exc}")
        parsed.append((row["client"], row["project"], day, minutes,
                       row.get("note", ""), billable, rate, currency))
    with conn:
        for client_name, project_name, day, minutes, note, billable, rate, cur in parsed:
            client = conn.execute(
                "SELECT * FROM clients WHERE name = ? COLLATE NOCASE",
                (client_name,),
            ).fetchone()
            if client is None:
                conn.execute(
                    "INSERT INTO clients (name, rate_cents, currency) VALUES (?,?,?)",
                    (client_name, rate or 0, cur or "USD"),
                )
                client = get_client(conn, client_name)
            project = conn.execute(
                "SELECT * FROM projects WHERE client_id = ? "
                "AND name = ? COLLATE NOCASE",
                (client["id"], project_name),
            ).fetchone()
            if project is None:
                conn.execute(
                    "INSERT INTO projects (client_id, name, rate_cents, currency) "
                    "VALUES (?,?,?,?)",
                    (client["id"], project_name,
                     client["rate_cents"] if rate is None else rate,
                     client["currency"] if cur is None else cur),
                )
                project = get_project(conn, f"{client_name}/{project_name}")
            conn.execute(
                "INSERT INTO entries (project_id, day, minutes, note, billable) "
                "VALUES (?,?,?,?,?)",
                (project["id"], day.isoformat(), minutes, note,
                 1 if billable else 0),
            )
    return len(parsed)


def all_entries(conn):
    return conn.execute(
        "SELECT e.id, e.day, c.name AS client, p.name AS project, e.minutes, "
        "e.note, e.billable, p.rate_cents, p.currency, i.number AS invoice "
        "FROM entries e JOIN projects p ON p.id = e.project_id "
        "JOIN clients c ON c.id = p.client_id "
        "LEFT JOIN invoices i ON i.id = e.invoice_id ORDER BY e.day, e.id"
    ).fetchall()


def export_entries(conn, fmt, out_path):
    out = Path(out_path)
    if out.exists():
        raise FreelanceError(f"Refusing to overwrite existing file: {out}")
    rows = all_entries(conn)
    if fmt == "json":
        data = [
            {
                "id": r["id"], "date": r["day"], "client": r["client"],
                "project": r["project"], "minutes": r["minutes"],
                "note": r["note"], "billable": bool(r["billable"]),
                "rate": fmt_money(r["rate_cents"]), "currency": r["currency"],
                "invoice": r["invoice"],
            }
            for r in rows
        ]
        out.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    else:
        with out.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(["id", "date", "client", "project", "minutes",
                             "note", "billable", "rate", "currency", "invoice"])
            for r in rows:
                writer.writerow([r["id"], r["day"], r["client"], r["project"],
                                 r["minutes"], r["note"], r["billable"],
                                 fmt_money(r["rate_cents"]), r["currency"],
                                 r["invoice"] or ""])
    return len(rows)


def invoice_html(client, invoice, lines, rounding):
    rows = []
    for entry, billed_minutes, amount in lines:
        rows.append(
            "<tr><td>{}</td><td>{}</td><td>{}</td><td>{} min</td>"
            "<td>{}</td><td>{}</td></tr>".format(
                html.escape(entry["day"]),
                html.escape(entry["project_name"]),
                html.escape(entry["note"]),
                billed_minutes,
                fmt_money(entry["rate_cents"], invoice["currency"]) + "/h",
                fmt_money(amount, invoice["currency"]),
            )
        )
    tax_row = ""
    if invoice["tax_cents"]:
        tax_row = (
            f"<tr><td colspan='5'>Tax ({html.escape(invoice['tax_percent'])}%)</td>"
            f"<td>{fmt_money(invoice['tax_cents'], invoice['currency'])}</td></tr>"
        )
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>Invoice {html.escape(invoice['number'])}</title>
<style>body{{font-family:sans-serif;margin:2em}}table{{border-collapse:collapse}}
td,th{{border:1px solid #999;padding:.4em .8em;text-align:left}}</style></head>
<body>
<h1>Invoice {html.escape(invoice['number'])}</h1>
<p>Bill to: <strong>{html.escape(client['name'])}</strong>
{html.escape(client['email'])}<br>
Issued: {invoice['issued']} &middot; Due: {invoice['due']}</p>
<table>
<tr><th>Date</th><th>Project</th><th>Note</th><th>Billed</th><th>Rate</th><th>Amount</th></tr>
{''.join(rows)}
<tr><td colspan="5">Subtotal</td><td>{fmt_money(invoice['subtotal_cents'], invoice['currency'])}</td></tr>
{tax_row}
<tr><td colspan="5"><strong>Total</strong></td>
<td><strong>{fmt_money(invoice['total_cents'], invoice['currency'])}</strong></td></tr>
</table>
<p>Generated offline by Freelance Hours Offline ({DEVELOPER}).</p>
</body></html>
"""


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def build_parser():
    parser = argparse.ArgumentParser(
        prog="freelance_hours.py",
        description="Offline time tracking and invoicing for freelancers. "
                    f"By {DEVELOPER}.",
    )
    parser.add_argument("--db", default="freelance.db",
                        help="SQLite database file (default: freelance.db)")
    parser.add_argument("--version", action="version",
                        version=f"%(prog)s {__version__} by {DEVELOPER}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("add-client", help="Add a client")
    p.add_argument("name")
    p.add_argument("--email", default="")
    p.add_argument("--rate", default="0", help="Default hourly rate, e.g. 60")
    p.add_argument("--currency", default="USD")

    p = sub.add_parser("add-project", help="Add a project for a client")
    p.add_argument("client")
    p.add_argument("name")
    p.add_argument("--rate", default=None, help="Hourly rate (default: client's)")
    p.add_argument("--currency", default=None)

    sub.add_parser("clients", help="List clients")
    sub.add_parser("projects", help="List projects")

    p = sub.add_parser("start", help="Start the timer on a project")
    p.add_argument("project", help="Project name or Client/Project")
    p.add_argument("--note", default="")
    p.add_argument("--at", default=None, help="Start time YYYY-MM-DDTHH:MM")

    p = sub.add_parser("stop", help="Stop the timer and log the entry")
    p.add_argument("--at", default=None, help="Stop time YYYY-MM-DDTHH:MM")
    p.add_argument("--non-billable", action="store_true")

    sub.add_parser("status", help="Show the running timer")

    p = sub.add_parser("log", help="Log time manually")
    p.add_argument("project")
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--minutes", type=int)
    group.add_argument("--hours", help="Decimal hours, e.g. 1.5")
    p.add_argument("--date", default=None)
    p.add_argument("--note", default="")
    p.add_argument("--non-billable", action="store_true")

    p = sub.add_parser("entries", help="List time entries")
    p.add_argument("--unbilled", action="store_true")

    p = sub.add_parser("invoice", help="Invoice unbilled billable hours")
    p.add_argument("client")
    p.add_argument("--project", default=None)
    p.add_argument("--from", dest="date_from", default=None)
    p.add_argument("--to", dest="date_to", default=None)
    p.add_argument("--rounding", type=int, default=0, choices=ROUNDING_CHOICES,
                   help="Round each entry up to this many minutes")
    p.add_argument("--tax-percent", default="0")
    p.add_argument("--due-days", type=int, default=30)
    p.add_argument("--date", default=None, help="Issue date (default: today)")
    p.add_argument("--out", default=None, help="Write a printable HTML invoice")

    sub.add_parser("invoices", help="List invoices with balances")

    p = sub.add_parser("pay", help="Record a payment on an invoice")
    p.add_argument("invoice_id", type=int)
    p.add_argument("amount")
    p.add_argument("--date", default=None)

    p = sub.add_parser("report", help="Unbilled, outstanding, overdue, collected")
    p.add_argument("--as-of", default=None)

    p = sub.add_parser("import", help="Import entries from CSV (all-or-nothing)")
    p.add_argument("file")

    p = sub.add_parser("export", help="Export entries to CSV or JSON")
    p.add_argument("--format", choices=("csv", "json"), default="csv")
    p.add_argument("--out", required=True)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    conn = connect(args.db)
    try:
        return run(conn, args)
    except FreelanceError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()


def run(conn, args):
    cmd = args.command
    if cmd == "add-client":
        add_client(conn, args.name, args.email,
                   parse_money(args.rate, "rate"), parse_currency(args.currency))
        print(f"Client added: {args.name} "
              f"({fmt_money(parse_money(args.rate), parse_currency(args.currency))}/h)")
    elif cmd == "add-project":
        rate = parse_money(args.rate, "rate") if args.rate is not None else None
        currency = parse_currency(args.currency) if args.currency else None
        add_project(conn, args.client, args.name, rate, currency)
        project = get_project(conn, f"{args.client}/{args.name}")
        print(f"Project added: {project['client_name']}/{project['name']} "
              f"({fmt_money(project['rate_cents'], project['currency'])}/h)")
    elif cmd == "clients":
        for row in conn.execute("SELECT * FROM clients ORDER BY name"):
            print(f"{row['name']}\t{row['email']}\t"
                  f"{fmt_money(row['rate_cents'], row['currency'])}/h")
    elif cmd == "projects":
        for row in conn.execute(
                "SELECT p.*, c.name AS client_name FROM projects p "
                "JOIN clients c ON c.id = p.client_id ORDER BY c.name, p.name"):
            print(f"{row['client_name']}/{row['name']}\t"
                  f"{fmt_money(row['rate_cents'], row['currency'])}/h")
    elif cmd == "start":
        at = parse_datetime(args.at) if args.at else None
        project, started = start_timer(conn, args.project, args.note, at)
        print(f"Timer started: {project['client_name']}/{project['name']} "
              f"at {started.isoformat(timespec='minutes')}")
    elif cmd == "stop":
        at = parse_datetime(args.at) if args.at else None
        entry_id, minutes, row = stop_timer(conn, at, not args.non_billable)
        print(f"Logged entry #{entry_id}: {fmt_hours(minutes)} on "
              f"{row['client_name']}/{row['project_name']}")
    elif cmd == "status":
        status = timer_status(conn)
        if status is None:
            print("No timer running.")
        else:
            row, started, elapsed = status
            print(f"Running: {row['client_name']}/{row['project_name']} "
                  f"since {started.isoformat(timespec='minutes')} "
                  f"({elapsed // 3600}h {(elapsed % 3600) // 60:02d}m elapsed)")
    elif cmd == "log":
        if args.minutes is not None:
            minutes = args.minutes
        else:
            try:
                minutes = int((Decimal(args.hours) * 60).quantize(
                    Decimal("1"), rounding=ROUND_HALF_UP))
            except InvalidOperation:
                raise FreelanceError(f"Invalid hours: {args.hours!r}")
        day = parse_date(args.date) if args.date else None
        entry_id = log_entry(conn, args.project, minutes, day, args.note,
                             not args.non_billable)
        project = get_project(conn, args.project)
        print(f"Logged entry #{entry_id}: {fmt_hours(minutes)} on "
              f"{project['client_name']}/{project['name']}")
    elif cmd == "entries":
        rows = all_entries(conn)
        shown = 0
        for r in rows:
            if args.unbilled and (not r["billable"] or r["invoice"]):
                continue
            state = r["invoice"] or ("unbilled" if r["billable"] else "non-billable")
            print(f"#{r['id']} {r['day']} {r['client']}/{r['project']} "
                  f"{fmt_hours(r['minutes'])} [{state}] {r['note']}".rstrip())
            shown += 1
        if shown == 0:
            print("No entries.")
    elif cmd == "invoice":
        try:
            tax = Decimal(args.tax_percent)
        except InvalidOperation:
            raise FreelanceError(f"Invalid tax percent: {args.tax_percent!r}")
        invoice, lines = create_invoice(
            conn, args.client, args.project,
            parse_date(args.date_from, "--from") if args.date_from else None,
            parse_date(args.date_to, "--to") if args.date_to else None,
            args.rounding, tax, args.due_days,
            parse_date(args.date) if args.date else None,
        )
        client = get_client(conn, args.client)
        print(f"Invoice {invoice['number']} (id {invoice['id']}) for "
              f"{client['name']}: {len(lines)} entries, "
              f"total {fmt_money(invoice['total_cents'], invoice['currency'])}, "
              f"due {invoice['due']}")
        if args.out:
            out = Path(args.out)
            if out.exists():
                raise FreelanceError(
                    f"Invoice created, but refusing to overwrite {out}")
            out.write_text(invoice_html(client, invoice, lines, args.rounding),
                           encoding="utf-8")
            print(f"Printable invoice written to {out}")
    elif cmd == "invoices":
        rows = conn.execute(
            "SELECT i.*, c.name AS client_name FROM invoices i "
            "JOIN clients c ON c.id = i.client_id ORDER BY i.id").fetchall()
        if not rows:
            print("No invoices.")
        for inv in rows:
            _, paid, balance = invoice_balance(conn, inv["id"])
            state = "paid" if balance == 0 else (
                "overdue" if parse_date(inv["due"]) < date.today() else "open")
            print(f"#{inv['id']} {inv['number']} {inv['client_name']} "
                  f"total {fmt_money(inv['total_cents'], inv['currency'])} "
                  f"paid {fmt_money(paid, inv['currency'])} "
                  f"balance {fmt_money(balance, inv['currency'])} "
                  f"due {inv['due']} [{state}]")
    elif cmd == "pay":
        invoice, paid, balance = record_payment(
            conn, args.invoice_id, parse_money(args.amount),
            parse_date(args.date) if args.date else None)
        print(f"Payment recorded on {invoice['number']}: "
              f"paid {fmt_money(paid, invoice['currency'])}, "
              f"balance {fmt_money(balance, invoice['currency'])}")
    elif cmd == "report":
        data = report(conn, parse_date(args.as_of) if args.as_of else None)
        print(f"Report as of {data['as_of']} ({data['invoice_count']} invoices)")
        if data["unbilled"]:
            for currency, (minutes, amount) in sorted(data["unbilled"].items()):
                print(f"Unbilled: {fmt_hours(minutes)} = "
                      f"{fmt_money(amount, currency)}")
        else:
            print("Unbilled: none")
        for label, totals in (("Outstanding", data["outstanding"]),
                              ("Overdue", data["overdue"]),
                              ("Collected", data["collected"])):
            if totals:
                for currency, amount in sorted(totals.items()):
                    print(f"{label}: {fmt_money(amount, currency)}")
            else:
                print(f"{label}: none")
        for row in data["by_project"]:
            print(f"{row['client_name']}/{row['project_name']}: "
                  f"{fmt_hours(row['minutes'])} total, "
                  f"{fmt_hours(row['billable_minutes'])} billable")
    elif cmd == "import":
        count = import_csv(conn, args.file)
        print(f"Imported {count} entries from {args.file}")
    elif cmd == "export":
        count = export_entries(conn, args.format, args.out)
        print(f"Exported {count} entries to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
