"""Builds assets/medicines/lebanon_medicine_prices.csv from official MOPH sources.

Sources (both published by the Lebanese Ministry of Public Health):
  1. Drugs Public Price List (XLS) - code, registration, brand, strength,
     presentation, form, agent, manufacturer, country, public price.
     https://www.moph.gov.lb/en/Pages/3/3101/drugs-public-price-list
  2. Lebanon National Drug Index (LNDI) - ATC code and active ingredients,
     which the price list does not contain.
     https://www.moph.gov.lb/en/Drugs/index/3/4848/lebanon-national-drug-index-lndi-

The two are joined on (normalized brand name, public price), falling back to
(brand, strength) and then brand alone when that is unambiguous. A row the
LNDI does not match keeps the ingredients the previous list (--previous, the
committed CSV by default) had for the same MOPH code, brand and strength;
those came from the LNDI too. Rows that still cannot be joined keep their
price-list data with empty ingredients.

If the LNDI pages come back without the drug table (MOPH changed the page or
turned the request away), the build goes on with the previous list's
ingredients and prints a ::warning:: saying what the page returned.

Usage:
  pip install xlrd openpyxl
  python tools/build_medicine_dataset.py --xls path/to/WebMarketed.xls \
      [--cache-dir .moph_cache] [--delay 2.0] [--previous old.csv]

The LNDI pages are cached in --cache-dir so re-runs do not hit the MOPH
server again. Keep --delay polite; the script fetches ~60 pages.
"""

import argparse
import csv
import datetime
import html
import os
import re
import sys
import time
import urllib.request

import xlrd

LNDI_PAGE_URL = "https://www.moph.gov.lb/en/Drugs/index/3/4848/page:{page}/limit:100"
PRICE_LIST_URL = "https://www.moph.gov.lb/en/Pages/3/3101/drugs-public-price-list"
LNDI_URL = "https://www.moph.gov.lb/en/Drugs/index/3/4848/lebanon-national-drug-index-lndi-"
OUTPUT = os.path.join(os.path.dirname(__file__), "..", "assets", "medicines", "lebanon_medicine_prices.csv")
# The same browser-like agent update_moph_dataset.py uses for the price list,
# which the MOPH server accepts.
USER_AGENT = "Mozilla/5.0 (PharmaLens dataset builder)"
# Columns that come from the LNDI and can be carried over from the last list.
LNDI_COLUMNS = ("generic_name", "active_ingredients", "atc_code", "brand_generic")

COLUMNS = [
    "medicine_id", "registration_number", "brand_name", "generic_name",
    "active_ingredients", "atc_code", "brand_generic", "strength", "form",
    "pack", "company", "agent", "country", "official_price_lbp", "currency",
    "last_updated",
]
# "source", "source_url" and "notes" were dropped in 2026-10: they were the
# same on every row (or repeated other columns) and made up two thirds of the
# file every phone downloads. The app links to PRICE_LIST_URL itself.


def norm(value):
    value = (value or "").upper()
    return re.sub(r"[^A-Z0-9%.]+", "", value)


def fetch(url, cache_path, delay):
    if os.path.exists(cache_path):
        with open(cache_path, encoding="utf-8", errors="replace") as handle:
            return handle.read()
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=90) as response:
        body = response.read().decode("utf-8", errors="replace")
    # Only pages with the drug table are cached, so a block or error page is
    # not reused by later local runs.
    if parse_lndi_page(body):
        with open(cache_path, "w", encoding="utf-8") as handle:
            handle.write(body)
    time.sleep(delay)
    return body


CELL = re.compile(r'<td[^>]*>\s*<a[^>]*class="drugLink"[^>]*>(.*?)</a>\s*</td>', re.S)
ROW = re.compile(r"<tr>(.*?)</tr>", re.S)


def parse_lndi_page(body):
    rows = []
    for row_html in ROW.findall(body):
        cells = [html.unescape(re.sub(r"<!--.*?-->|<[^>]+>", "", c)).strip() for c in CELL.findall(row_html)]
        if len(cells) != 7:
            continue
        atc, name, brand_generic, ingredients, dosage, form, price = cells
        price_digits = re.sub(r"[^0-9]", "", price)
        rows.append({
            "atc": atc,
            "name": name,
            "brand_generic": brand_generic,
            "ingredients": ingredients,
            "dosage": dosage,
            "form": form,
            "price": int(price_digits) if price_digits else None,
        })
    return rows


def last_page(body):
    pages = [int(p) for p in re.findall(r"/page:(\d+)/", body)]
    return max(pages) if pages else 1


def one_line(text):
    return " ".join((text or "").split())


def split_ingredients(text):
    """'Paracetamol - 500mg, Diphenhydramine HCl - 25mg' -> ['Paracetamol', 'Diphenhydramine HCl']"""
    names = []
    for part in re.split(r",\s*(?=[A-Za-z])", text or ""):
        name = one_line(re.split(r"\s+-\s+", part, maxsplit=1)[0]).strip(" ,;|")
        if name and name not in names:
            names.append(name)
    return names


def describe_page(body):
    """A short, printable account of a page, for the log."""
    title = re.search(r"<title[^>]*>(.*?)</title>", body, re.I | re.S)
    text = " ".join(html.unescape(re.sub(r"<script.*?</script>|<style.*?</style>|<[^>]+>", " ", body,
                                         flags=re.I | re.S)).split())
    return (f"{len(body)} characters, title {one_line(title[1]) if title else 'none'!r}, "
            f"text starts {text[:200]!r}")


def load_lndi(cache_dir, delay):
    """LNDI rows, or [] when the pages no longer hold the drug table."""
    os.makedirs(cache_dir, exist_ok=True)
    url = LNDI_PAGE_URL.format(page=1)
    try:
        first = fetch(url, os.path.join(cache_dir, "lndi_1.html"), delay)
    except Exception as error:  # urllib raises several types for network errors
        print(f"::warning::Could not read the MOPH drug index (LNDI) at {url}: {error}. "
              "Ingredients are carried over from the previous list.", file=sys.stderr)
        return []
    rows = parse_lndi_page(first)
    if not rows:
        print(f"::warning::The MOPH drug index (LNDI) page {url} has no drug table the script can read "
              f"({describe_page(first)}). MOPH changed the page or turned the request away; update "
              "parse_lndi_page() in tools/build_medicine_dataset.py. Ingredients are carried over from "
              "the previous list, so new registrations get none until then.", file=sys.stderr)
        return []
    total = last_page(first)
    for page in range(2, total + 1):
        body = fetch(LNDI_PAGE_URL.format(page=page), os.path.join(cache_dir, f"lndi_{page}.html"), delay)
        rows.extend(parse_lndi_page(body))
        print(f"LNDI page {page}/{total}: {len(rows)} rows", file=sys.stderr)
    return rows


REQUIRED_COLUMNS = ("Code", "Brand name", "Public Price LL")


def load_previous(path):
    """The last list's rows by MOPH code, or {} when there is none."""
    try:
        with open(path, encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle))
    except OSError:
        return {}
    previous = {}
    for row in rows:
        if row.get("medicine_id") and row.get("active_ingredients"):
            previous.setdefault(row["medicine_id"], row)
    return previous


def carry_over(row, previous):
    """Copies the LNDI columns from the last list's row for the same product.
    The code, brand and strength must all match, so a code MOPH reused for
    another product never gets the old product's ingredients."""
    old = previous.get(row["medicine_id"])
    if (old is None or norm(old.get("brand_name")) != norm(row["brand_name"])
            or norm(old.get("strength")) != norm(row["strength"])):
        return False
    for column in LNDI_COLUMNS:
        row[column] = old.get(column, "")
    return True


def read_sheet(path):
    """(header, data rows, cell -> ISO date) for the first sheet of an .xls or
    .xlsx file. The format is read from the file itself, not its name: MOPH
    publishes both."""
    with open(path, "rb") as handle:
        magic = handle.read(8)

    if magic.startswith(b"PK"):  # .xlsx (a zip)
        import openpyxl

        book = openpyxl.load_workbook(path, read_only=True, data_only=True)
        rows = [list(row) for row in book.worksheets[0].iter_rows(values_only=True)]
        rows = [["" if value is None else value for value in row] for row in rows]
        if not rows:
            raise SystemExit(f"{path} is empty.")

        def to_date(value):
            if isinstance(value, datetime.datetime):
                return value.date().isoformat()
            if isinstance(value, datetime.date):
                return value.isoformat()
            if isinstance(value, (int, float)):
                return excel_date(value, 0)
            return ""

        return [str(h).strip() for h in rows[0]], rows[1:], to_date

    if magic.startswith(b"\xd0\xcf\x11\xe0"):  # .xls (BIFF)
        book = xlrd.open_workbook(path)
        sheet = book.sheet_by_index(0)
        rows = [sheet.row_values(r) for r in range(sheet.nrows)]
        return [str(h).strip() for h in rows[0]], rows[1:], lambda value: excel_date(value, book.datemode)

    raise SystemExit(
        f"{path} is not an Excel file (starts with {magic!r}); MOPH may have returned an error page."
    )


def excel_date(value, datemode):
    try:
        return datetime.datetime(*xlrd.xldate_as_tuple(float(value), datemode)).date().isoformat()
    except Exception:
        return ""


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--xls", required=True)
    parser.add_argument("--cache-dir", default=".moph_cache")
    parser.add_argument("--delay", type=float, default=2.0)
    parser.add_argument("--output", default=OUTPUT)
    parser.add_argument("--previous", default=OUTPUT,
                        help="last list, whose ingredients fill rows the LNDI does not match")
    args = parser.parse_args()

    header, data_rows, to_date = read_sheet(args.xls)
    col = {name: index for index, name in enumerate(header)}
    missing = [name for name in REQUIRED_COLUMNS if name not in col]
    if missing:
        raise SystemExit(
            f"The MOPH sheet has no {', '.join(missing)} column; its columns are {header}. "
            "MOPH changed the sheet layout: update build_medicine_dataset.py."
        )

    lndi = load_lndi(args.cache_dir, args.delay)
    previous = load_previous(args.previous)
    # In GitHub Actions (run by update_moph_dataset.py), lets the workflow
    # flag the run after the new prices are published.
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as handle:
            handle.write(f"lndi_rows={len(lndi)}\n")
    by_price, by_strength, by_brand = {}, {}, {}
    for row in lndi:
        brand = norm(row["name"])
        by_price.setdefault((brand, row["price"]), []).append(row)
        by_strength.setdefault((brand, norm(row["dosage"])), []).append(row)
        by_brand.setdefault(brand, []).append(row)

    def pick(candidates):
        if not candidates:
            return None
        ingredient_sets = {tuple(split_ingredients(c["ingredients"])) for c in candidates}
        return candidates[0] if len(ingredient_sets) == 1 else None

    output_rows, joined, carried = [], 0, 0
    for values in data_rows:
        values = list(values) + [""] * (len(header) - len(values))

        def get(name):
            value = values[col[name]] if name in col else ""
            if isinstance(value, float) and value.is_integer():
                value = int(value)
            # The app reads the CSV line by line, so fields must not contain
            # line breaks (a few MOPH cells do).
            return " ".join(str(value).split())

        brand = get("Brand name")
        if not brand:
            continue
        price_raw = values[col["Public Price LL"]]
        # A number, or text such as "1,234,567" if MOPH ever formats it.
        price_text = re.sub(r"[^\d.]", "", str(price_raw))
        price = int(round(float(price_text))) if price_text.strip(".") else None
        key = norm(brand)

        match = pick(by_price.get((key, price), []))
        if match is None:
            match = pick(by_strength.get((key, norm(get("Strength"))), []))
        if match is None:
            match = pick(by_brand.get(key, []))
        if match is not None:
            joined += 1

        ingredients = split_ingredients(match["ingredients"]) if match else []
        updated = to_date(values[col["Exch_Dates"]]) if "Exch_Dates" in col else ""
        form = get("Form") or (match["form"] if match else "")

        row = {
            "medicine_id": get("Code"),
            "registration_number": get("Registration number"),
            "brand_name": brand,
            "generic_name": " + ".join(ingredients),
            # The app splits list fields on "|" (commas appear inside names).
            "active_ingredients": " | ".join(ingredients),
            "atc_code": match["atc"] if match else "",
            "brand_generic": match["brand_generic"] if match else "",
            "strength": get("Strength"),
            "form": form,
            "pack": get("Presentation"),
            "company": get("Manufacturer"),
            "agent": get("Agent"),
            "country": get("Country"),
            "official_price_lbp": price if price is not None else "",
            "currency": "LBP",
            "last_updated": updated,
        }
        if match is None and carry_over(row, previous):
            carried += 1
        output_rows.append(row)

    dates = [row["last_updated"] for row in output_rows if row["last_updated"]]
    if dates:
        list_date = max(set(dates), key=dates.count)
        for row in output_rows:
            row["last_updated"] = row["last_updated"] or list_date

    with open(args.output, "w", encoding="utf-8", newline="") as handle:
        # "\n" on every OS: the default "\r\n" made a rebuild on Linux (GitHub
        # Actions) look like every line changed.
        writer = csv.DictWriter(handle, fieldnames=COLUMNS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(output_rows)

    print(f"Wrote {len(output_rows)} medicines ({joined + carried} with ingredients: {joined} from the LNDI, "
          f"{carried} carried over from the previous list) to {args.output}", file=sys.stderr)


if __name__ == "__main__":
    main()
