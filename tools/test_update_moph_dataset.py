"""Offline tests for how update_moph_dataset.py finds the newest MOPH sheet,
for how build_medicine_dataset.py reads the MOPH drug index (LNDI) and copes
when it cannot, and for the change report each rebuild prints.

  python tools/test_update_moph_dataset.py

MOPH names its files by hand; every case below is a naming it has used or
plausibly could. The workflow runs these before each update.
"""

import contextlib
import csv
import datetime
import io
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build_medicine_dataset as builder  # noqa: E402
import update_moph_dataset as updater  # noqa: E402

TODAY = datetime.date(2026, 12, 20)
BASE = "/userfiles/files/HealthCareSystem/Pharmaceuticals/DrugsPublicPriceList"
UTC = datetime.timezone.utc


def link(path, text="Drugs Public Price List"):
    return f'<li><a href="{BASE}/{path}" target="_blank">{text}</a> according to decision no. 119/1 issued on 30/01/2020</li>\n'


def heading(date):
    return f'<div class="panel_heading">Drugs Prices According to the Exchange Rate Issued on {date}</div>\n'


OCTOBER = (
    heading("5/10/2026")
    + link("5-10-2026/WebMarketed20261005-19-10-2026.xls")
    + link("5-10-2026/web%20primary%20registered%20drugs%20-%2020261005.xlsx",
           "List of drugs according to decision 1489/1 dated 17/12/2021 (primary registration)")
    + link("5-10-2026/WebMarketed20261005.xls")
    + link("5-10-2026/WebNonMarketed20261005.xls", "Non Marketed Drugs Public Price List")
)


def find(page, uploads=None):
    """find_sheet with HEAD answered from `uploads` ({file name: datetime})."""
    uploads = uploads or {}
    asked = []

    def head(url):
        asked.append(url)
        for name, modified in uploads.items():
            if url.endswith(name):
                return {"last_modified": modified, "size": 3_000_000}
        return {}

    sheet = updater.find_sheet(page, head=head, today=TODAY)
    sheet["asked"] = asked
    return sheet


class FindSheetTest(unittest.TestCase):
    def test_revised_sheet_beats_the_original(self):
        sheet = find(OCTOBER)
        self.assertEqual(sheet["file"], "WebMarketed20261005-19-10-2026.xls")
        self.assertEqual(sheet["list_date"], "2026-10-05")
        self.assertEqual(sheet["published"], "2026-10-19")

    def test_stray_hyphen_after_the_date(self):
        # The November 2026 sheet that the old pattern missed.
        page = heading("11/11/2026") + link("11-11-2026/WebMarketed20261111-.xls") + OCTOBER
        sheet = find(page)
        self.assertEqual(sheet["file"], "WebMarketed20261111-.xls")
        self.assertEqual(sheet["published"], "2026-11-11")

    def test_odd_suffixes(self):
        for name in ("WebMarketed20261111 (1).xls", "WebMarketed20261111_final.xls",
                     "WebMarketed20261111-updated.xls", "WEBMARKETED20261111.XLS"):
            with self.subTest(name=name):
                page = heading("11/11/2026") + link(f"11-11-2026/{name}") + OCTOBER
                self.assertEqual(find(page)["file"], name)

    def test_other_date_formats(self):
        for name, expected in (("WebMarketed-11-11-2026.xls", "2026-11-11"),
                               ("WebMarketed_2026-11-11.xlsx", "2026-11-11"),
                               ("WebMarketed 11.11.2026.xls", "2026-11-11")):
            with self.subTest(name=name):
                page = link(f"prices/{name}") + OCTOBER
                sheet = find(page)
                self.assertEqual(sheet["file"], name)
                self.assertEqual(sheet["published"], expected)

    def test_no_date_in_name_uses_the_folder(self):
        page = heading("12/12/2026") + link("12-12-2026/WebMarketed.xls") + OCTOBER
        sheet = find(page)
        self.assertEqual(sheet["file"], "WebMarketed.xls")
        self.assertEqual(sheet["published"], "2026-12-12")

    def test_no_date_anywhere_uses_the_upload_time(self):
        page = link("WebMarketed.xls") + OCTOBER
        sheet = find(page, {"/WebMarketed.xls": datetime.datetime(2026, 12, 3, 9, 0, tzinfo=UTC)})
        self.assertEqual(sheet["file"], "WebMarketed.xls")
        self.assertEqual(sheet["published"], "2026-12-03")

    def test_renamed_file_found_by_its_link_text(self):
        page = heading("12/12/2026") + link("12-12-2026/Prices%20December.xls") + OCTOBER
        self.assertEqual(find(page)["file"], "Prices December.xls")

    def test_same_date_twice_takes_the_later_upload(self):
        page = (heading("12/12/2026")
                + link("12-12-2026/WebMarketed20261212.xls")
                + link("12-12-2026/WebMarketed20261212%20corrected.xls") + OCTOBER)
        sheet = find(page, {
            "/WebMarketed20261212.xls": datetime.datetime(2026, 12, 12, 8, 0, tzinfo=UTC),
            "/WebMarketed20261212%20corrected.xls": datetime.datetime(2026, 12, 14, 8, 0, tzinfo=UTC),
        })
        self.assertEqual(sheet["file"], "WebMarketed20261212 corrected.xls")
        self.assertEqual(sheet["published"], "2026-12-14")

    def test_reupload_under_the_same_name_moves_published(self):
        sheet = find(OCTOBER, {"/WebMarketed20261005-19-10-2026.xls": datetime.datetime(2026, 11, 2, 7, 0, tzinfo=UTC)})
        self.assertEqual(sheet["file"], "WebMarketed20261005-19-10-2026.xls")
        self.assertEqual(sheet["list_date"], "2026-10-05")
        self.assertEqual(sheet["published"], "2026-11-02")
        self.assertEqual(sheet["last_modified"], "2026-11-02T07:00:00+00:00")

    def test_non_marketed_and_primary_lists_are_never_chosen(self):
        page = (link("12-12-2026/WebNonMarketed20261212.xls", "Non Marketed Drugs Public Price List")
                + link("12-12-2026/web%20primary%20registered%20drugs%20-%2020261212.xlsx",
                       "List of drugs (primary registration)")
                + OCTOBER)
        with self.assertRaises(SystemExit):  # the 12-12 folder has no price list
            find(page)

    def test_impossible_and_future_dates_are_ignored(self):
        page = link("WebMarketed20991231.xls") + link("WebMarketed20261345.xls") + OCTOBER
        self.assertEqual(find(page)["file"], "WebMarketed20261005-19-10-2026.xls")

    def test_announced_release_without_a_recognized_sheet_fails(self):
        page = heading("12/12/2026") + link("12-12-2026/Liste.xls", "Liste des prix") + OCTOBER
        with self.assertRaises(SystemExit) as raised:
            find(page)
        self.assertIn("2026-12-12", str(raised.exception))

    def test_heading_alone_announces_a_release(self):
        page = heading("12/12/2026") + OCTOBER
        with self.assertRaises(SystemExit):
            find(page)

    def test_unknown_undated_spreadsheet_fails(self):
        page = link("Liste.xls", "Liste des prix") + OCTOBER
        with self.assertRaises(SystemExit):
            find(page)

    def test_old_unknown_spreadsheet_is_ignored(self):
        page = OCTOBER + link("1-1-2025/Archive.xls", "Archive")
        self.assertEqual(find(page)["file"], "WebMarketed20261005-19-10-2026.xls")

    def test_page_without_any_price_list_fails(self):
        with self.assertRaises(SystemExit):
            find("<html><body>Maintenance</body></html>")

    def test_dated_links_need_no_head_request_except_the_chosen_one(self):
        sheet = find(OCTOBER)
        self.assertEqual(len(sheet["asked"]), 1)


def lndi_row(code, brand, strength, ingredients="Paracetamol", atc="N02BE01"):
    return {
        "medicine_id": code, "registration_number": "", "brand_name": brand,
        "generic_name": ingredients, "active_ingredients": ingredients, "atc_code": atc,
        "brand_generic": "B", "strength": strength, "form": "Tablet", "pack": "20",
        "company": "", "agent": "", "country": "", "official_price_lbp": "100000",
        "currency": "LBP", "last_updated": "2026-12-03",
    }


LNDI_TABLE = (
    "<table><tr>" + "".join(
        f'<td><a class="drugLink" href="#">{cell}</a></td>'
        for cell in ("N02BE01", "PANADOL", "B", "Paracetamol - 500mg", "500mg", "Tablet", "150,000")
    ) + "</tr></table>"
)


class LndiFallbackTest(unittest.TestCase):
    """2026-12-08: the LNDI pages stopped holding the drug table, every rebuilt
    medicine lost its ingredients and every update was rejected."""

    def test_page_with_the_table_is_parsed(self):
        rows = builder.parse_lndi_page(LNDI_TABLE)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["price"], 150000)

    def test_page_without_the_table_gives_no_rows_and_a_warning(self):
        page = "<html><head><title>Request Rejected</title></head><body>Blocked</body></html>"
        log = io.StringIO()
        with tempfile.TemporaryDirectory() as cache, mock.patch.object(builder, "http_text", return_value=page), \
                contextlib.redirect_stderr(log):
            self.assertEqual(builder.load_lndi(cache, 0), ([], "unreadable"))
        self.assertIn("::warning::", log.getvalue())
        self.assertIn("Request Rejected", log.getvalue())

    def test_ingredients_carry_over_for_the_same_product(self):
        previous = {"1": lndi_row("1", "PANADOL", "500mg")}
        row = lndi_row("1", "Panadol", "500 mg", ingredients="", atc="")
        self.assertTrue(builder.carry_over(row, previous))
        self.assertEqual(row["active_ingredients"], "Paracetamol")
        self.assertEqual(row["atc_code"], "N02BE01")

    def test_a_reused_code_never_gets_another_products_ingredients(self):
        previous = {"1": lndi_row("1", "PANADOL", "500mg")}
        for brand, strength in (("ADOL", "500mg"), ("PANADOL", "1g")):
            row = lndi_row("1", brand, strength, ingredients="", atc="")
            self.assertFalse(builder.carry_over(row, previous))
            self.assertEqual(row["active_ingredients"], "")

    def test_build_without_the_lndi_keeps_the_previous_ingredients(self):
        header = ["Code", "Brand name", "Strength", "Public Price LL"]
        sheet = [[1, "PANADOL", "500mg", 160000], [2, "NEWDRUG", "10mg", 90000]]
        with tempfile.TemporaryDirectory() as work:
            previous = os.path.join(work, "old.csv")
            output = os.path.join(work, "new.csv")
            with open(previous, "w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=builder.COLUMNS, lineterminator="\n")
                writer.writeheader()
                writer.writerow(lndi_row("1", "PANADOL", "500mg"))
            argv = ["build", "--xls", "x.xls", "--previous", previous, "--output", output]
            with mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(builder, "read_sheet", return_value=(header, sheet, lambda value: "")), \
                    mock.patch.object(builder, "load_lndi", return_value=([], "unreadable")), \
                    mock.patch.dict(os.environ, {"GITHUB_OUTPUT": ""}), \
                    contextlib.redirect_stderr(io.StringIO()):
                builder.main()
            with open(output, encoding="utf-8", newline="") as handle:
                rows = {row["medicine_id"]: row for row in csv.DictReader(handle)}
        self.assertEqual(rows["1"]["active_ingredients"], "Paracetamol")
        self.assertEqual(rows["1"]["official_price_lbp"], "160000")
        self.assertEqual(rows["2"]["active_ingredients"], "")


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
        body = '{"html": ' + __import__("json").dumps(new_index_page([FOSEAL])) + ', "total": 6000}'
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


class RefreshIndexTest(unittest.TestCase):
    """The daily run rebuilds from an unchanged sheet so drug index changes
    reach the app; the 6-hourly run does not."""

    SHEET = {"file": "WebMarketed20261203-8-12-2026.xls", "url": "https://www.moph.gov.lb/x.xls",
             "published": "2026-12-08", "list_date": "2026-12-03", "last_modified": "Mon, 08 Dec 2026 10:00:00 GMT",
             "size": "123"}

    def run_update(self, *flags):
        import hashlib
        content = b"sheet"
        current = {"version": "v1", "published": "2026-12-08", "source_url": self.SHEET["url"],
                   "source_last_modified": self.SHEET["last_modified"], "source_size": "123",
                   "source_sha256": hashlib.sha256(content).hexdigest()}
        built = mock.Mock(side_effect=SystemExit("built"))
        with mock.patch.object(sys, "argv", ["update", *flags]), \
                mock.patch.object(updater, "latest_sheet", return_value=self.SHEET), \
                mock.patch.object(updater, "read_manifest", return_value=current), \
                mock.patch.object(updater, "http_get", return_value=content), \
                mock.patch.object(updater.subprocess, "run", built), \
                mock.patch.dict(os.environ, {"GITHUB_OUTPUT": ""}), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                updater.main()
            except SystemExit as stop:
                return str(stop)
        return "unchanged"

    def test_the_regular_run_skips_an_unchanged_sheet(self):
        self.assertEqual(self.run_update(), "unchanged")

    def test_refresh_index_rebuilds_an_unchanged_sheet(self):
        self.assertEqual(self.run_update("--refresh-index"), "built")

    def test_refresh_index_never_goes_back_to_an_older_sheet(self):
        with mock.patch.dict(self.SHEET, {"published": "2026-12-01"}):
            self.assertEqual(self.run_update("--refresh-index"), "unchanged")


if __name__ == "__main__":
    unittest.main(verbosity=1)
