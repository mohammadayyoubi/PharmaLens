"""Offline tests for how build_medicine_dataset.py reads the MOPH drug index
page and builds the list from it, and for what update_moph_dataset.py
publishes and reports.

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


class BuildRowsTest(unittest.TestCase):
    """Each drug on the page keeps the MOPH code, pack and companies of the
    same drug in the previous list; a drug that matches none is new."""

    def build(self, drugs, previous):
        rows, counts = builder.build_rows(drugs, previous, "2026-12-12")
        return {row["brand_name"] + " " + str(row["official_price_lbp"]): row for row in rows}, counts

    def test_same_name_and_price_keeps_the_code_and_pack(self):
        rows, counts = self.build([drug("5719", "PANADOL", "500mg", 100000)], [lndi_row("1", "Panadol", "500mg")])
        row = rows["PANADOL 100000"]
        self.assertEqual((row["medicine_id"], row["pack"], row["registration_number"], row["lndi_id"]),
                         ("1", "20", "1/1", "5719"))
        self.assertEqual(counts["new"], 0)

    def test_two_packs_repriced_keep_their_own_codes(self):
        previous = [lndi_row("7310", "FOSEAL-800", "", "Sevelamer HCl", price="470345", pack="10"),
                    lndi_row("8183", "FOSEAL-800", "", "Sevelamer HCl", price="7977094", pack="180")]
        drugs = [drug("2", "FOSEAL-800", "800mg", 8100000, "Sevelamer HCl - 800mg"),
                 drug("1", "FOSEAL-800", "800mg", 480000, "Sevelamer HCl - 800mg")]
        rows, _ = self.build(drugs, previous)
        self.assertEqual((rows["FOSEAL-800 480000"]["medicine_id"], rows["FOSEAL-800 480000"]["pack"]), ("7310", "10"))
        self.assertEqual((rows["FOSEAL-800 8100000"]["medicine_id"], rows["FOSEAL-800 8100000"]["pack"]),
                         ("8183", "180"))

    def test_a_new_drug_gets_an_id_from_the_page_and_no_borrowed_details(self):
        rows, counts = self.build([drug("6001", "NEWDRUG", "10mg", 90000, "Newcillin - 10mg")],
                                  [lndi_row("1", "PANADOL", "500mg")])
        row = rows["NEWDRUG 90000"]
        self.assertEqual((row["medicine_id"], row["pack"], row["company"]), ("L6001", "", ""))
        self.assertEqual(counts["new"], 1)

    def test_a_reused_name_with_other_ingredients_is_not_matched(self):
        rows, _ = self.build([drug("9", "ADOL", "500mg", 120000, "Ibuprofen - 400mg")],
                             [lndi_row("1", "ADOL", "500mg", price="100000")])
        self.assertEqual(rows["ADOL 120000"]["medicine_id"], "L9")

    def test_the_page_id_keeps_the_code_through_a_repricing(self):
        old = dict(lndi_row("1", "PANADOL", "500mg"), lndi_id="5719")
        rows, _ = self.build([drug("5719", "PANADOL", "650mg", 450000)], [old])
        self.assertEqual(rows["PANADOL 450000"]["medicine_id"], "1")

    def test_an_id_that_now_names_another_drug_is_not_trusted(self):
        old = dict(lndi_row("1", "PANADOL", "500mg"), lndi_id="5719")
        rows, _ = self.build([drug("5719", "ADOL", "500mg", 150000), drug("5720", "PANADOL", "500mg", 100000)], [old])
        self.assertEqual(rows["PANADOL 100000"]["medicine_id"], "1")
        self.assertEqual(rows["ADOL 150000"]["medicine_id"], "L5719")

    def test_a_renumbered_index_is_matched_by_name_and_price(self):
        # 2026-12-14: MOPH added drugs in the middle of its table, and every
        # drug after them moved to the next id. Two packs of one brand that
        # swap numbers look alike, so no id is trusted once many have moved.
        previous, drugs = [], []
        for n in range(40):
            for pack, price in ((10, 100000 + n), (30, 900000 + n)):
                previous.append(dict(lndi_row(f"{n}-{pack}", f"BRAND{n}", "5mg", price=str(price), pack=str(pack)),
                                     lndi_id=str(len(previous) + 1)))
        page = [("NEWBRAND", 500000)] + [(r["brand_name"], int(r["official_price_lbp"])) for r in previous]
        drugs = [drug(str(i), name, "5mg", price) for i, (name, price) in enumerate(page, 1)]
        with contextlib.redirect_stderr(io.StringIO()) as err:
            rows, counts = self.build(drugs, previous)
        self.assertIn("renumbered", err.getvalue())
        for row in previous:
            got = rows[f"{row['brand_name']} {row['official_price_lbp']}"]
            self.assertEqual((got["medicine_id"], got["pack"]), (row["medicine_id"], row["pack"]))
        self.assertEqual((counts["new"], rows["NEWBRAND 500000"]["medicine_id"]), (1, "L1"))

    def test_drugs_without_a_price_are_left_out(self):
        rows, counts = self.build([drug("1", "A", "1mg", None), drug("2", "B", "1mg", 5000)], [])
        self.assertEqual(list(rows), ["B 5000"])
        self.assertEqual(counts["unpriced"], 1)

    def test_the_date_moves_only_when_the_list_changed(self):
        old = dict(lndi_row("1", "PANADOL", "500mg"), lndi_id="5719", strength="500mg", form="Tablet",
                   generic_name="Paracetamol", active_ingredients="Paracetamol")
        same = [drug("5719", "PANADOL", "500mg", 100000)]
        rows, _ = self.build(same, [old])
        self.assertEqual(rows["PANADOL 100000"]["last_updated"], "2026-12-03")
        rows, _ = self.build([drug("5719", "PANADOL", "500mg", 110000)], [old])
        self.assertEqual(rows["PANADOL 110000"]["last_updated"], "2026-12-12")

    def test_main_builds_nothing_from_a_partly_read_page(self):
        with tempfile.TemporaryDirectory() as work:
            output = os.path.join(work, "new.csv")
            argv = ["build", "--output", output, "--previous", os.path.join(work, "none.csv")]
            with mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(builder, "load_lndi", return_value=([drug("1", "A", "1mg", 1)], "partial")), \
                    mock.patch.dict(os.environ, {"GITHUB_OUTPUT": ""}), self.assertRaises(SystemExit):
                builder.main()
            self.assertFalse(os.path.exists(output))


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
                    mock.patch.object(sys, "argv", ["update"]), \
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
        self.assertTrue(manifest["version"].startswith(manifest["published"] + "_moph-index_"))
        self.assertEqual(manifest["source_url"], builder.LNDI_VIEW_URL)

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
