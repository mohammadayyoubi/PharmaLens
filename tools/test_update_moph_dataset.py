"""Offline tests for how update_moph_dataset.py finds MOPH's newest price
sheet, how build_medicine_dataset.py builds the list from it and the drug
index, and what update_moph_dataset.py publishes and reports.

  python tools/test_update_moph_dataset.py

The workflow runs these before each update. Add a case whenever MOPH
surprises us.
"""

import contextlib
import csv
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build_medicine_dataset as builder  # noqa: E402
import update_moph_dataset as updater  # noqa: E402


def lndi_row(code, brand, strength, ingredients="Paracetamol", atc="N02BE01", price="100000", pack="20"):
    """A row of the committed list."""
    return {
        "medicine_id": code, "registration_number": f"{code}/1", "brand_name": brand,
        "generic_name": ingredients, "active_ingredients": ingredients, "atc_code": atc,
        "brand_generic": "B", "strength": strength, "form": "Tablet", "pack": pack,
        "company": "Maker", "agent": "Agent", "country": "Lebanon", "official_price_lbp": price,
        "currency": "LBP", "last_updated": "2026-12-03", "lndi_id": "",
    }


def drug(lndi_id, name, dosage, price, ingredients="Paracetamol - 500mg", atc="N02BE01", form="Tablet"):
    """A row as parse_lndi_page() returns it."""
    return {"lndi_id": lndi_id, "atc": atc, "name": name, "brand_generic": "B", "ingredients": ingredients,
            "dosage": dosage, "form": form, "price": price}


# A row as the 2026-12 drug index page serves it (saved page, ?page=3).
def new_index_row(drug_id, atc, name, bg, ingredients, dosage, form, price):
    return f"""<tr class="drug-row" data-drug-id="{drug_id}">
    <td class="drug-click"><a class="facility-link">{atc}</a></td>
    <td class="drug-click"><a class="facility-link">{name}</a></td>
    <td class="drug-click">{bg}</td>
    <td class="drug-click">{ingredients}</td>
    <td class="drug-click">{dosage}</td>
    <td class="drug-click">{form}</td>
    <td class="drug-click">
                            {price}
    </td>
</tr>
"""


def new_index_page(rows, last=375):
    header = ("<table><thead><tr><th>ATC</th><th>الإسم</th><th>ب / ج</th><th>المكونات</th>"
              "<th>الجرعة</th><th>الشكل الصيدلاني</th><th>السعر</th></tr></thead><tbody>")
    pages = "".join(
        f'<li class="page-item"><a class="page-link" href="https://www.moph.gov.lb/drugs-ajax/search?page={n}">{n}</a></li>'
        for n in sorted({*range(1, min(last, 4) + 1), last}))
    return header + "".join(rows) + f"</tbody></table><ul class=\"pagination\">{pages}</ul>"


FOSEAL = new_index_row("5719", "V03AE02", "FOSEAL-800", "G", "Sevelamer HCl - 800mg", "800mg",
                       "Tablet, film coated", "470,345 ل.ل")
NO_PRICE = new_index_row("5918", "N02BE01", "PARA &amp; CO", "B", "Paracetamol - 500mg, Caffeine - 65mg",
                         "500mg/65mg", "Tablet", "")


class NewDrugIndexTest(unittest.TestCase):
    """2026-12: MOPH moved the drug index to a new page whose table pages
    through /drugs-ajax/search?page=N, 16 drugs a page."""

    def test_rows_of_the_new_page_are_read(self):
        rows = builder.parse_lndi_page(new_index_page([FOSEAL, NO_PRICE]))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0], {
            "lndi_id": "5719", "atc": "V03AE02", "name": "FOSEAL-800", "brand_generic": "G",
            "ingredients": "Sevelamer HCl - 800mg", "dosage": "800mg", "form": "Tablet, film coated",
            "price": 470345,
        })
        self.assertEqual(rows[1]["name"], "PARA & CO")
        self.assertIsNone(rows[1]["price"])
        self.assertEqual(builder.split_ingredients(rows[1]["ingredients"]), ["Paracetamol", "Caffeine"])

    def test_the_last_page_comes_from_the_paging_links(self):
        self.assertEqual(builder.last_page(new_index_page([FOSEAL])), 375)
        self.assertEqual(builder.last_page('<a href="/en/Drugs/index/3/4848/page:60/limit:100">60</a>'), 60)
        self.assertEqual(builder.last_page("<p>no links</p>"), 1)

    def test_a_json_answer_is_unwrapped(self):
        body = '{"html": ' + json.dumps(new_index_page([FOSEAL])) + ', "total": 6000}'
        self.assertEqual(len(builder.parse_lndi_page(builder.page_html(body))), 1)

    def test_the_paging_address_is_tried_before_the_page_itself(self):
        urls = [url for url, _ in builder.lndi_page_urls(7)]
        self.assertEqual(urls[0], "https://www.moph.gov.lb/drugs-ajax/search?page=7")
        self.assertTrue(urls[1].startswith("https://www.moph.gov.lb/view/20121/") and urls[1].endswith("?page=7"))

    def test_every_page_is_read_and_duplicates_dropped(self):
        pages = {
            1: new_index_page([FOSEAL], last=3),
            2: new_index_page([NO_PRICE, FOSEAL], last=3),  # the list shifted while it was read
            3: new_index_page([new_index_row("12", "A01", "LAST", "B", "X - 1mg", "1mg", "Cream", "1,000")], last=3),
        }

        def answer(url, headers=None):
            page = int(url.rsplit("page=", 1)[1])
            return pages[page] if "drugs-ajax" in url else "<html>no table</html>"

        with tempfile.TemporaryDirectory() as cache, mock.patch.object(builder, "http_text", side_effect=answer), \
                contextlib.redirect_stderr(io.StringIO()):
            rows, status = builder.load_lndi(cache, 0)
        self.assertEqual(status, "ok")
        self.assertEqual([row["name"] for row in rows], ["FOSEAL-800", "PARA & CO", "LAST"])

    def test_falls_back_to_the_page_itself(self):
        def answer(url, headers=None):
            if "drugs-ajax" in url:
                raise OSError("404")
            return new_index_page([FOSEAL], last=1)

        with tempfile.TemporaryDirectory() as cache, mock.patch.object(builder, "http_text", side_effect=answer), \
                contextlib.redirect_stderr(io.StringIO()):
            rows, status = builder.load_lndi(cache, 0)
        self.assertEqual((len(rows), status), (1, "ok"))

    def test_a_missing_page_is_reported_not_fatal(self):
        def answer(url, headers=None):
            if url.endswith("page=2"):
                return "<html><title>Busy</title></html>"
            return new_index_page([FOSEAL], last=2)

        log = io.StringIO()
        with tempfile.TemporaryDirectory() as cache, mock.patch.object(builder, "http_text", side_effect=answer), \
                mock.patch.object(builder.time, "sleep"), contextlib.redirect_stderr(log):
            rows, status = builder.load_lndi(cache, 0)
        self.assertEqual((len(rows), status), (1, "partial"))
        self.assertIn("1 of 2", log.getvalue())


def write_list(path, rows):
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=builder.COLUMNS, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


class ChangeReportTest(unittest.TestCase):
    """Each rebuild says which medicines are new, removed, repriced or changed."""

    def compare(self, old, new):
        with tempfile.TemporaryDirectory() as work:
            old_path, new_path = os.path.join(work, "old.csv"), os.path.join(work, "new.csv")
            write_list(old_path, old)
            write_list(new_path, new)
            return updater.compare_lists(old_path, new_path)

    def test_new_removed_repriced_and_changed_details(self):
        kept = lndi_row("1", "PANADOL", "500mg")
        repriced = dict(lndi_row("2", "ADOL", "500mg"), official_price_lbp="120000")
        new_atc = dict(lndi_row("3", "FEVADOL", "500mg"), atc_code="N02BE51", last_updated="2026-12-10")
        changes = self.compare(
            [kept, lndi_row("2", "ADOL", "500mg"), lndi_row("3", "FEVADOL", "500mg"), lndi_row("4", "GONE", "1mg")],
            [kept, repriced, new_atc, lndi_row("5", "FOSEAL-800", "800mg")],
        )
        self.assertEqual([r["medicine_id"] for r in changes["added"]], ["5"])
        self.assertEqual([r["medicine_id"] for r in changes["removed"]], ["4"])
        self.assertEqual([n["medicine_id"] for _, n in changes["repriced"]], ["2"])
        # last_updated moves with every sheet and is not a change of details.
        self.assertEqual([(n["medicine_id"], cols) for _, n, cols in changes["details"]], [("3", ["atc_code"])])
        self.assertEqual(updater.change_counts(changes), "1 new, 1 removed, 1 repriced, 1 with changed details")

    def test_report_lists_examples_and_goes_to_the_run_summary(self):
        old = [lndi_row(str(i), f"DRUG{i}", "1mg") for i in range(30)]
        changes = self.compare(old, [dict(r, official_price_lbp="200000") for r in old])
        with tempfile.TemporaryDirectory() as work:
            summary = os.path.join(work, "summary.md")
            with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": summary}), \
                    contextlib.redirect_stderr(io.StringIO()):
                updater.publish_report(changes)
            with open(summary, encoding="utf-8") as handle:
                report = handle.read()
        self.assertIn("**Price changes (30)**", report)
        self.assertIn("100,000 LBP → 200,000 LBP", report)
        self.assertIn("… and 10 more", report)

    def test_nothing_changed(self):
        rows = [lndi_row("1", "PANADOL", "500mg")]
        self.assertEqual(updater.change_counts(self.compare(rows, rows)),
                         "0 new, 0 removed, 0 repriced, 0 with changed details")


class OldLayoutTest(unittest.TestCase):
    """The index page before 2026-12 (drugLink cells) still parses."""

    def test_old_rows_are_read(self):
        table = "<table><tr>" + "".join(
            f'<td><a class="drugLink" href="#">{cell}</a></td>'
            for cell in ("N02BE01", "PANADOL", "B", "Paracetamol - 500mg", "500mg", "Tablet", "150,000")
        ) + "</tr></table>"
        rows = builder.parse_lndi_page(table)
        self.assertEqual((len(rows), rows[0]["price"]), (1, 150000))

    def test_a_page_without_the_table_is_unreadable_and_says_why(self):
        page = "<html><head><title>Request Rejected</title></head><body>Blocked</body></html>"
        log = io.StringIO()
        with tempfile.TemporaryDirectory() as cache, mock.patch.object(builder, "http_text", return_value=page), \
                contextlib.redirect_stderr(log):
            self.assertEqual(builder.load_lndi(cache, 0), ([], "unreadable"))
        self.assertIn("::warning::", log.getvalue())
        self.assertIn("Request Rejected", log.getvalue())


def sheet_row(code, brand, price, strength="500mg", pack="20", registration=None):
    """A row of the price sheet as sheet_records() returns it."""
    return {"Code": code, "Registration number": registration or f"{code}/1", "Brand name": brand,
            "Strength": strength, "Presentation": pack, "Form": "", "Agent": "Agent", "Manufacturer": "Maker",
            "Country": "Lebanon", "Public Price LL": str(price), "price": price}


SHEET_HEADER = ["Code", "Registration number", "Brand name", "Strength", "Presentation", "Form", "Agent",
                "Manufacturer", "Country", "Public Price LL", "Pharmacist Margin", "Stratum"]


class SheetRecordsTest(unittest.TestCase):
    """The price sheet is read as MOPH lays it out (2026-12-14 sheet)."""

    def test_rows_are_read_and_prices_rounded(self):
        rows = [[16.0, "12345/1", "PANADOL", "500mg", "20 Tablets", "", "Agent\nCo", "GSK", "UK", 184335.83, 0.2, 1],
                ["", "", "", "", "", "", "", "", "", "", "", ""]]
        (record,) = builder.sheet_records(SHEET_HEADER, rows)
        self.assertEqual((record["Code"], record["Agent"], record["price"]), ("16", "Agent Co", 184336))

    def test_a_row_without_a_price_keeps_an_empty_price(self):
        (record,) = builder.sheet_records(SHEET_HEADER, [[7, "", "SOLUTION", "", "", "", "", "", "", "", "", ""]])
        self.assertIsNone(record["price"])

    def test_a_changed_layout_fails_and_names_the_columns(self):
        with self.assertRaises(SystemExit) as caught:
            builder.sheet_records(["Code", "Name", "Price"], [])
        self.assertIn("Brand name", str(caught.exception))

    def test_an_error_page_saved_as_xls_is_rejected(self):
        with tempfile.TemporaryDirectory() as work:
            path = os.path.join(work, "sheet.xls")
            with open(path, "wb") as handle:
                handle.write(b"<html>Request Rejected</html>")
            with self.assertRaises(SystemExit):
                builder.read_sheet(path)


class BuildRowsTest(unittest.TestCase):
    """The price sheet gives every medicine, its MOPH code and price; the drug
    index only adds ingredients, ATC code and brand/generic, matched by brand
    and price. The index's row numbers are never trusted: MOPH renumbers them
    whenever it adds a drug (2026-12-14)."""

    def build(self, sheet, drugs, previous=()):
        rows, counts = builder.build_rows(sheet, drugs, {r["medicine_id"]: r for r in previous}, "2026-12-16")
        return {row["medicine_id"]: row for row in rows}, counts

    def test_the_sheet_gives_code_price_and_pack_and_the_index_the_ingredients(self):
        rows, counts = self.build([sheet_row("16", "PANADOL", 100000)],
                                  [drug("5719", "PANADOL", "500mg", 100000, "Paracetamol - 500mg")])
        row = rows["16"]
        self.assertEqual((row["official_price_lbp"], row["pack"], row["registration_number"]), (100000, "20", "16/1"))
        self.assertEqual((row["active_ingredients"], row["atc_code"]), ("Paracetamol", "N02BE01"))
        self.assertEqual(counts["index"], 1)

    def test_a_price_one_pound_off_still_matches(self):
        rows, _ = self.build([sheet_row("16", "PANADOL", 100001)], [drug("1", "PANADOL", "650mg", 100000)])
        self.assertEqual(rows["16"]["atc_code"], "N02BE01")

    def test_renumbered_index_ids_do_not_move_codes(self):
        # The same drugs, every id shifted by one: codes and prices stay put.
        sheet = [sheet_row("7310", "FOSEAL-800", 470345, "800mg", "10"),
                 sheet_row("8183", "FOSEAL-800", 7977094, "800mg", "180")]
        before = [drug("1", "FOSEAL-800", "800mg", 470345, "Sevelamer HCl - 800mg"),
                  drug("2", "FOSEAL-800", "800mg", 7977094, "Sevelamer HCl - 800mg")]
        after = [drug("1", "NEWDRUG", "1mg", 5000, "Newcillin - 1mg")] + [
            dict(d, lndi_id=str(int(d["lndi_id"]) + 1)) for d in before]
        first, _ = self.build(sheet, before)
        second, _ = self.build(sheet, after, first.values())
        for code in ("7310", "8183"):
            self.assertEqual((second[code]["official_price_lbp"], second[code]["pack"]),
                             (first[code]["official_price_lbp"], first[code]["pack"]))
        self.assertEqual(second["7310"]["active_ingredients"], "Sevelamer HCl")

    def test_the_sheet_s_form_picks_between_packs_at_one_price(self):
        # 2026-12-14 sheet: BETNOVATE ointment and cream cost the same.
        sheet = [dict(sheet_row("612", "BETNOVATE", 279519, "0.1% w/w", "30g"), Form="Ointment")]
        drugs = [drug("1", "BETNOVATE", "0.1% w/w", 279519, "Betamethasone (valerate)", form="Cream"),
                 drug("2", "BETNOVATE", "0.1% w/w", 279519, "Betamethasone (valerate)", form="Ointment")]
        rows, _ = self.build(sheet, drugs)
        self.assertEqual((rows["612"]["form"], rows["612"]["lndi_id"]), ("Ointment", "2"))

    def test_a_brand_with_two_different_drugs_is_not_guessed(self):
        rows, counts = self.build([sheet_row("9", "ADOL", 120000, "1mg")],
                                  [drug("1", "ADOL", "500mg", 100000, "Paracetamol - 500mg"),
                                   drug("2", "ADOL", "400mg", 110000, "Ibuprofen - 400mg")])
        self.assertEqual((rows["9"]["active_ingredients"], counts["without"]), ("", 1))

    def test_an_unmatched_row_keeps_last_list_s_ingredients_for_the_same_code_and_brand(self):
        old = lndi_row("16", "PANADOL", "500mg", ingredients="Paracetamol")
        rows, counts = self.build([sheet_row("16", "PANADOL", 100000)], [], [old])
        self.assertEqual((rows["16"]["active_ingredients"], counts["carried"]), ("Paracetamol", 1))
        rows, _ = self.build([sheet_row("16", "OTHERBRAND", 100000)], [], [old])
        self.assertEqual(rows["16"]["active_ingredients"], "")

    def test_rows_without_a_price_stay_with_an_empty_price(self):
        rows, counts = self.build([sheet_row("1", "A", None), sheet_row("2", "B", 5000)], [])
        self.assertEqual((rows["1"]["official_price_lbp"], counts["unpriced"]), ("", 1))

    def test_a_code_listed_twice_keeps_its_first_row(self):
        rows, _ = self.build([sheet_row("1", "A", 5000), sheet_row("1", "B", 6000)], [])
        self.assertEqual(list(rows), ["1"])
        self.assertEqual(rows["1"]["brand_name"], "A")

    def test_the_date_moves_only_when_the_list_changed(self):
        sheet = [sheet_row("16", "PANADOL", 100000)]
        first, _ = self.build(sheet, [drug("5719", "PANADOL", "500mg", 100000)])
        old = [dict(first["16"], last_updated="2026-12-03")]
        # The index renumbered the drug: not a change.
        same, _ = self.build(sheet, [drug("5800", "PANADOL", "500mg", 100000)], old)
        self.assertEqual((same["16"]["last_updated"], same["16"]["lndi_id"]), ("2026-12-03", "5719"))
        moved, _ = self.build([sheet_row("16", "PANADOL", 110000)], [drug("5800", "PANADOL", "500mg", 110000)], old)
        self.assertEqual(moved["16"]["last_updated"], "2026-12-16")

    def test_main_builds_from_the_sheet_when_the_index_cannot_be_read(self):
        with tempfile.TemporaryDirectory() as work:
            output = os.path.join(work, "new.csv")
            argv = ["build", "--xls", "sheet.xls", "--output", output, "--previous", os.path.join(work, "none.csv")]
            err = io.StringIO()
            with mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(builder, "read_sheet", return_value=(SHEET_HEADER, [
                        [16, "1/1", "PANADOL", "500mg", "20", "", "A", "M", "UK", 100000, 0, 1]])), \
                    mock.patch.object(builder, "load_lndi", return_value=([], "unreadable")), \
                    mock.patch.dict(os.environ, {"GITHUB_OUTPUT": ""}), contextlib.redirect_stderr(err):
                builder.main()
            with open(output, encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))
        self.assertEqual([(r["medicine_id"], r["official_price_lbp"]) for r in rows], [("16", "100000")])
        self.assertIn("::warning::", err.getvalue())


def price_page(*links):
    return "<html><body>" + "".join(f'<p><a href="{href}">{text}</a></p>' for href, text in links) + "</body></html>"


class FindSheetTest(unittest.TestCase):
    """The newest marketed-drugs sheet on the price list page (links as the
    page served them on 2026-12-16)."""

    base = "https://www.moph.gov.lb/storage/pharmaceutical/drugs-public-price-list/drugs-public-price-list-2026/"
    old = "https://www.moph.gov.lb/userfiles/files/HealthCareSystem/Pharmaceuticals/DrugsPublicPriceList/"

    def find(self, page, last_modified=lambda url: None):
        return updater.find_sheet(page, updater.PRICE_LIST_URL, last_modified=last_modified,
                                  today=updater.datetime.date(2026, 12, 16))

    def test_the_latest_amended_marketed_sheet_wins(self):
        page = price_page(
            (self.old + "11-11-2026/WebMarketed20261111-19-11-2026.xls", "&nbsp;"),
            (self.base + "drugs-public-price-list-3-12-2026/webmarketed20261203-14-12-2026.xls",
             "لائحة أسعار مبيع الأدوية من العموم معّدلة بتاريخ 14/12/2026"),
            (self.base + "webmarketed20261203-8-12-2026.xls", "معّدلة بتاريخ 8/12/2026"),
            (self.old + "3-12-2026/web%20primary%20registered%20drugs%20-%2020261203.xlsx", "التسجيل المبدئي"),
            (self.old + "3-12-2026/WebMarketed20261203-.xls", "لائحة أسعار مبيع الأدوية من العموم"),
            (self.old + "3-12-2026/WebNonMarketed20261203.xls", "لائحة الأدوية غير المسوّقة"),
        )
        sheet = self.find(page)
        self.assertEqual((sheet["file"], sheet["release"].isoformat()),
                         ("webmarketed20261203-14-12-2026.xls", "2026-12-14"))

    def test_non_marketed_and_primary_sheets_are_never_picked(self):
        page = price_page((self.old + "3-12-2026/WebNonMarketed20261215.xls", ""),
                          (self.old + "3-12-2026/web%20primary%20registered%20drugs%20-%2020261215.xlsx", ""))
        self.assertIsNone(self.find(page))

    def test_a_sheet_without_a_date_is_dated_by_the_server(self):
        page = price_page((self.old + "WebMarketed.xls", ""), (self.old + "3-12-2026/WebMarketed20261203-.xls", ""))
        sheet = self.find(page, last_modified=lambda url: updater.datetime.date(2026, 12, 15))
        self.assertEqual(sheet["file"], "WebMarketed.xls")

    def test_no_sheet_anywhere_fails_and_says_where_to_look(self):
        with mock.patch.object(updater, "http_get", return_value=b"<html>nothing</html>"), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
            updater.latest_sheet()
        self.assertIn("PRICE_LIST_URLS", str(caught.exception))

    def test_an_error_page_instead_of_the_sheet_is_rejected(self):
        with tempfile.TemporaryDirectory() as work, \
                mock.patch.object(updater, "http_get", return_value=b"<html>Request Rejected</html>"), \
                self.assertRaises(SystemExit):
            updater.download_sheet({"url": "https://x/y.xls", "file": "y.xls"}, work)


class UpdateTest(unittest.TestCase):
    """update_moph_dataset.py publishes only a changed, sane list."""

    def run_update(self, old_rows, new_rows, manifest):
        with tempfile.TemporaryDirectory() as work:
            csv_path, manifest_path = os.path.join(work, "list.csv"), os.path.join(work, "list.json")
            write_list(csv_path, old_rows)
            with open(manifest_path, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(manifest))

            def build(command, check):
                write_list(command[command.index("--output") + 1], new_rows)

            out = io.StringIO()
            with mock.patch.object(updater, "CSV_PATH", csv_path), \
                    mock.patch.object(updater, "MANIFEST_PATH", manifest_path), \
                    mock.patch.object(updater.subprocess, "run", side_effect=build), \
                    mock.patch.object(sys, "argv", ["update", "--xls", "webmarketed20261203-14-12-2026.xls"]), \
                    mock.patch.dict(os.environ, {"GITHUB_OUTPUT": "", "GITHUB_STEP_SUMMARY": ""}), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                updater.main()
                manifest = updater.read_manifest()
            return out.getvalue(), manifest

    def rows(self, count, price="100000"):
        return [dict(lndi_row(str(i), f"DRUG{i}", "1mg", price=price), lndi_id=str(i)) for i in range(count)]

    def test_an_unchanged_list_is_not_published(self):
        output, manifest = self.run_update(self.rows(1200), self.rows(1200), {"version": "v1", "rows": 1200})
        self.assertIn("changed=false", output)
        self.assertEqual(manifest["version"], "v1")

    def test_a_changed_list_moves_the_manifest_forward(self):
        old_manifest = {"version": "2026-12-03_x", "published": "2026-12-03", "rows": 1200}
        new = self.rows(1200)
        new[0]["official_price_lbp"] = "120000"
        output, manifest = self.run_update(self.rows(1200), new, old_manifest)
        self.assertIn("changed=true", output)
        self.assertIn("0 new, 0 removed, 1 repriced", output)
        self.assertGreater(manifest["published"], "2026-12-03")
        self.assertTrue(manifest["version"].startswith(manifest["published"] + "_webmarketed20261203-14-12-2026_"))
        self.assertEqual(manifest["source_file"], "webmarketed20261203-14-12-2026.xls")

    def test_a_price_jump_names_examples(self):
        new = self.rows(1200)
        for row in new[:300]:
            row["official_price_lbp"] = "900000"
        with self.assertRaises(SystemExit) as caught:
            self.run_update(self.rows(1200), new, {"version": "v1", "rows": 1200})
        self.assertIn("300 of 1200 prices changed more than threefold, e.g. 0 DRUG0 100,000 -> 900,000",
                      str(caught.exception))

    def test_a_list_that_lost_many_medicines_is_rejected(self):
        with self.assertRaises(SystemExit):
            self.run_update(self.rows(1200), self.rows(1100)[:900], {"version": "v1", "rows": 1200})


if __name__ == "__main__":
    unittest.main(verbosity=1)
