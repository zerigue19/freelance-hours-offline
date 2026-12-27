"""Tests for Freelance Hours Offline. Developer: Zeraig Amine."""

import sys
import tempfile
import unittest
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import freelance_hours as fh


class FreelanceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "test.db")
        self.conn = fh.connect(self.db)
        fh.add_client(self.conn, "Acme Studio", "hi@acme.example", 6000, "USD")
        fh.add_project(self.conn, "Acme Studio", "Website")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    # -- parsing -----------------------------------------------------------
    def test_parse_money(self):
        self.assertEqual(fh.parse_money("49.99"), 4999)
        self.assertEqual(fh.parse_money("60"), 6000)
        self.assertEqual(fh.parse_money("0.005"), 1)  # half-up

    def test_parse_money_rejects(self):
        with self.assertRaises(fh.FreelanceError):
            fh.parse_money("abc")
        with self.assertRaises(fh.FreelanceError):
            fh.parse_money("-5")

    def test_parse_currency(self):
        self.assertEqual(fh.parse_currency("eur"), "EUR")
        with self.assertRaises(fh.FreelanceError):
            fh.parse_currency("EURO")

    def test_parse_date_rejects(self):
        with self.assertRaises(fh.FreelanceError):
            fh.parse_date("27/12/2026")

    # -- clients and projects ---------------------------------------------
    def test_project_inherits_client_rate(self):
        project = fh.get_project(self.conn, "Website")
        self.assertEqual(project["rate_cents"], 6000)
        self.assertEqual(project["currency"], "USD")

    def test_duplicate_client_rejected(self):
        with self.assertRaises(fh.FreelanceError):
            fh.add_client(self.conn, "acme studio")

    def test_unknown_client_and_project(self):
        with self.assertRaises(fh.FreelanceError):
            fh.add_project(self.conn, "Nobody", "X")
        with self.assertRaises(fh.FreelanceError):
            fh.get_project(self.conn, "Nope")

    def test_ambiguous_project_name(self):
        fh.add_client(self.conn, "Beta", "", 5000, "EUR")
        fh.add_project(self.conn, "Beta", "Website")
        with self.assertRaises(fh.FreelanceError):
            fh.get_project(self.conn, "Website")
        project = fh.get_project(self.conn, "Beta/Website")
        self.assertEqual(project["currency"], "EUR")

    # -- entries and timer --------------------------------------------------
    def test_log_entry(self):
        entry_id = fh.log_entry(self.conn, "Website", 90, date(2026, 12, 20),
                                "Homepage")
        rows = fh.all_entries(self.conn)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], entry_id)
        self.assertEqual(rows[0]["minutes"], 90)

    def test_log_rejects_non_positive(self):
        with self.assertRaises(fh.FreelanceError):
            fh.log_entry(self.conn, "Website", 0)

    def test_timer_round_trip(self):
        fh.start_timer(self.conn, "Website", "Design",
                       at=datetime(2026, 12, 27, 9, 0))
        status = fh.timer_status(self.conn, at=datetime(2026, 12, 27, 10, 30))
        self.assertEqual(status[2], 5400)
        entry_id, minutes, _ = fh.stop_timer(
            self.conn, at=datetime(2026, 12, 27, 10, 30))
        self.assertEqual(minutes, 90)
        self.assertIsNone(fh.timer_status(self.conn))

    def test_second_timer_rejected(self):
        fh.start_timer(self.conn, "Website", at=datetime(2026, 12, 27, 9, 0))
        with self.assertRaises(fh.FreelanceError):
            fh.start_timer(self.conn, "Website")

    def test_stop_without_timer_rejected(self):
        with self.assertRaises(fh.FreelanceError):
            fh.stop_timer(self.conn)

    def test_timer_minutes_round_up(self):
        fh.start_timer(self.conn, "Website", at=datetime(2026, 12, 27, 9, 0, 0))
        _, minutes, _ = fh.stop_timer(
            self.conn, at=datetime(2026, 12, 27, 9, 1, 10))
        self.assertEqual(minutes, 2)

    # -- billing math --------------------------------------------------------
    def test_rounded_minutes(self):
        self.assertEqual(fh.rounded_minutes(37, 0), 37)
        self.assertEqual(fh.rounded_minutes(37, 15), 45)
        self.assertEqual(fh.rounded_minutes(45, 15), 45)
        self.assertEqual(fh.rounded_minutes(7, 6), 12)

    def test_entry_amount(self):
        self.assertEqual(fh.entry_amount_cents(60, 6000), 6000)
        self.assertEqual(fh.entry_amount_cents(37, 6000, 15), 4500)
        self.assertEqual(fh.entry_amount_cents(10, 5000), 833)  # 8.333 -> 833

    # -- invoicing -----------------------------------------------------------
    def test_invoice_marks_entries_billed(self):
        fh.log_entry(self.conn, "Website", 120, date(2026, 12, 20))
        fh.log_entry(self.conn, "Website", 60, date(2026, 12, 21))
        invoice, lines = fh.create_invoice(
            self.conn, "Acme Studio", issued=date(2026, 12, 27))
        self.assertEqual(invoice["total_cents"], 18000)
        self.assertEqual(invoice["number"], "INV-2026-0001")
        self.assertEqual(invoice["due"], "2027-01-26")
        self.assertEqual(len(lines), 2)
        with self.assertRaises(fh.FreelanceError):  # nothing left to bill
            fh.create_invoice(self.conn, "Acme Studio")

    def test_invoice_skips_non_billable(self):
        fh.log_entry(self.conn, "Website", 60, date(2026, 12, 20),
                     billable=False)
        with self.assertRaises(fh.FreelanceError):
            fh.create_invoice(self.conn, "Acme Studio")

    def test_invoice_rounding_and_tax(self):
        fh.log_entry(self.conn, "Website", 37, date(2026, 12, 20))
        invoice, lines = fh.create_invoice(
            self.conn, "Acme Studio", rounding=15,
            tax_percent=Decimal("10"), issued=date(2026, 12, 27))
        self.assertEqual(lines[0][1], 45)
        self.assertEqual(invoice["subtotal_cents"], 4500)
        self.assertEqual(invoice["tax_cents"], 450)
        self.assertEqual(invoice["total_cents"], 4950)

    def test_invoice_date_range(self):
        fh.log_entry(self.conn, "Website", 60, date(2026, 11, 30))
        fh.log_entry(self.conn, "Website", 60, date(2026, 12, 20))
        invoice, lines = fh.create_invoice(
            self.conn, "Acme Studio", date_from=date(2026, 12, 1),
            issued=date(2026, 12, 27))
        self.assertEqual(len(lines), 1)
        self.assertEqual(invoice["total_cents"], 6000)

    def test_invoice_mixed_currency_refused(self):
        fh.add_project(self.conn, "Acme Studio", "Euro Job", 5000, "EUR")
        fh.log_entry(self.conn, "Website", 60, date(2026, 12, 20))
        fh.log_entry(self.conn, "Euro Job", 60, date(2026, 12, 20))
        with self.assertRaises(fh.FreelanceError):
            fh.create_invoice(self.conn, "Acme Studio")
        invoice, _ = fh.create_invoice(self.conn, "Acme Studio",
                                       project_ref="Euro Job")
        self.assertEqual(invoice["currency"], "EUR")
        self.assertEqual(invoice["total_cents"], 5000)

    def test_invoice_project_of_other_client_refused(self):
        fh.add_client(self.conn, "Beta", "", 5000, "EUR")
        fh.add_project(self.conn, "Beta", "App")
        with self.assertRaises(fh.FreelanceError):
            fh.create_invoice(self.conn, "Acme Studio", project_ref="App")

    # -- payments and report --------------------------------------------------
    def _invoice_180(self):
        fh.log_entry(self.conn, "Website", 180, date(2026, 12, 20))
        invoice, _ = fh.create_invoice(self.conn, "Acme Studio",
                                       issued=date(2026, 12, 1),
                                       due_days=14)
        return invoice

    def test_partial_and_full_payment(self):
        invoice = self._invoice_180()
        _, paid, balance = fh.record_payment(self.conn, invoice["id"], 8000)
        self.assertEqual((paid, balance), (8000, 10000))
        _, paid, balance = fh.record_payment(self.conn, invoice["id"], 10000)
        self.assertEqual(balance, 0)
        with self.assertRaises(fh.FreelanceError):
            fh.record_payment(self.conn, invoice["id"], 100)

    def test_overpayment_refused(self):
        invoice = self._invoice_180()
        with self.assertRaises(fh.FreelanceError):
            fh.record_payment(self.conn, invoice["id"], 18001)

    def test_report_totals(self):
        invoice = self._invoice_180()  # due 2026-12-15
        fh.record_payment(self.conn, invoice["id"], 8000)
        fh.log_entry(self.conn, "Website", 60, date(2026, 12, 26))
        data = fh.report(self.conn, as_of=date(2026, 12, 27))
        self.assertEqual(data["unbilled"]["USD"], (60, 6000))
        self.assertEqual(data["outstanding"]["USD"], 10000)
        self.assertEqual(data["overdue"]["USD"], 10000)
        self.assertEqual(data["collected"]["USD"], 8000)

    # -- import / export --------------------------------------------------------
    def test_import_csv_creates_client_and_project(self):
        csv_path = Path(self.tmp.name) / "time.csv"
        csv_path.write_text(
            "client,project,date,minutes,note,billable,rate,currency\n"
            "Gamma,Logo,2026-12-20,90,First draft,1,45,EUR\n"
            "Gamma,Logo,2026-12-21,30,Call,0,45,EUR\n",
            encoding="utf-8")
        self.assertEqual(fh.import_csv(self.conn, csv_path), 2)
        project = fh.get_project(self.conn, "Gamma/Logo")
        self.assertEqual(project["rate_cents"], 4500)
        self.assertEqual(project["currency"], "EUR")

    def test_import_is_all_or_nothing(self):
        csv_path = Path(self.tmp.name) / "bad.csv"
        csv_path.write_text(
            "client,project,date,minutes\n"
            "Gamma,Logo,2026-12-20,90\n"
            "Gamma,Logo,not-a-date,30\n",
            encoding="utf-8")
        with self.assertRaises(fh.FreelanceError) as ctx:
            fh.import_csv(self.conn, csv_path)
        self.assertIn("Line 3", str(ctx.exception))
        self.assertEqual(len(fh.all_entries(self.conn)), 0)

    def test_import_missing_column(self):
        csv_path = Path(self.tmp.name) / "bad2.csv"
        csv_path.write_text("client,date,minutes\nGamma,2026-12-20,90\n",
                            encoding="utf-8")
        with self.assertRaises(fh.FreelanceError):
            fh.import_csv(self.conn, csv_path)

    def test_export_and_no_overwrite(self):
        fh.log_entry(self.conn, "Website", 60, date(2026, 12, 20), "Work")
        out = Path(self.tmp.name) / "out.csv"
        self.assertEqual(fh.export_entries(self.conn, "csv", out), 1)
        self.assertIn("Website", out.read_text(encoding="utf-8"))
        with self.assertRaises(fh.FreelanceError):
            fh.export_entries(self.conn, "csv", out)
        out_json = Path(self.tmp.name) / "out.json"
        fh.export_entries(self.conn, "json", out_json)
        self.assertIn('"minutes": 60', out_json.read_text(encoding="utf-8"))

    def test_invoice_html_escapes(self):
        fh.log_entry(self.conn, "Website", 60, date(2026, 12, 20),
                     "<script>alert(1)</script>")
        invoice, lines = fh.create_invoice(self.conn, "Acme Studio")
        client = fh.get_client(self.conn, "Acme Studio")
        page = fh.invoice_html(client, invoice, lines, 0)
        self.assertNotIn("<script>alert", page)
        self.assertIn("&lt;script&gt;", page)
        self.assertIn(invoice["number"], page)


if __name__ == "__main__":
    unittest.main()
