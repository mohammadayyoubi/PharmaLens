"""Builds assets/medicines/lebanon_medicine_prices.csv from official MOPH sources.

Sources (both published by the Lebanese Ministry of Public Health):
  1. Drugs Public Price List (XLS) - code, registration, brand, strength,
     presentation, form, agent, manufacturer, country, public price.
     https://www.moph.gov.lb/en/Pages/3/3101/drugs-public-price-list
  2. Lebanon National Drug Index (LNDI) - ATC code and active ingredients,
     which the price list does not contain. Since 2026-12 it is the page
     "الدليل الوطني للأدوية المسجّلة في لبنان" (LNDI_VIEW_URL), whose table is
     paged through LNDI_AJAX_URL (?page=N, 16 drugs a page, ~375 pages).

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
      [--cache-dir .moph_cache] [--delay 1.0] [--previous old.csv]

The LNDI pages are cached in --cache-dir so re-runs do not hit the MOPH
server again. Keep --delay polite; the script fetches every LNDI page.
"""

import argparse
import csv
import datetime
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

import xlrd

PRICE_LIST_URL = "https://www.moph.gov.lb/en/Pages/3/3101/drugs-public-price-list"
# The drug index page (2026-12 site) and the address its table pages through.
LNDI_VIEW_URL = ("https://www.moph.gov.lb/view/20121/"
                 + urllib.parse.quote("الدليل-الوطني-للأدوية-المسجّلة-في-لبنان-20000"))
LNDI_AJAX_URL = "https://www.moph.gov.lb/drugs-ajax/search?page={page}"
LNDI_URL = LNDI_VIEW_URL
OUTPUT = os.path.join(os.path.dirname(__file__), "..", "assets", "medicines", "lebanon_medicine_prices.csv")
# The same browser-like agent update_moph_dataset.py uses for the price list,
# which the MOPH server accepts.
USER_AGENT = "Mozilla/5.0 (PharmaLens dataset builder)"
# Columns that come from the LNDI and can be carried over from the last list.
LNDI_COLUMNS = ("generic_name", "active_ingredients", "atc_code", "brand_generic")
# More pages than this means the paging links were misread.
MAX_LNDI_PAGES = 2000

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


def http_text(url, headers=None):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    with urllib.request.urlopen(request, timeout=90) as response:
        return response.read().decode("utf-8", errors="replace")


def page_html(body):
    """The page's HTML. The paging address may answer with JSON that wraps
    the table's HTML; then every string in it is joined."""
    stripped = body.lstrip()
    if not stripped.startswith(("{", "[")):
        return body
    try:
        data = json.loads(stripped)
    except ValueError:
        return body
    strings = []

    def walk(value):
        if isinstance(value, str):
            strings.append(value)
        elif isinstance(value, dict):
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(data)
    return "\n".join(strings)


def lndi_page_urls(page):
    """Where page N of the index can be read, in the order to try them: the
    table's own paging address (what the page's links point to), then the
    page itself with ?page=N."""
    return [
        (LNDI_AJAX_URL.format(page=page),
         {"X-Requested-With": "XMLHttpRequest", "Referer": LNDI_VIEW_URL,
          "Accept": "text/html, application/json;q=0.9, */*;q=0.8"}),
        (f"{LNDI_VIEW_URL}?page={page}", {}),
    ]


def fetch_lndi_page(page, cache_dir, delay):
    """(HTML of index page N, the address it came from). Tries each address
    until one holds the drug table; returns the last answer otherwise."""
    cache_path = os.path.join(cache_dir, f"lndi_{page}.html")
    if os.path.exists(cache_path):
        with open(cache_path, encoding="utf-8", errors="replace") as handle:
            return handle.read(), cache_path
    body, url, errors = "", "", []
    for url, headers in lndi_page_urls(page):
        try:
            body = page_html(http_text(url, headers))
        except Exception as error:  # urllib raises several types for network errors
            errors.append(f"{url}: {error}")
            body = ""
            continue
        finally:
            time.sleep(delay)
        if parse_lndi_page(body):
            # Only pages with the drug table are cached, so a block or error
            # page is not reused by later local runs.
            with open(cache_path, "w", encoding="utf-8") as handle:
                handle.write(body)
            return body, url
    if not body and errors:
        raise OSError("; ".join(errors))
    return body, url


ROW = re.compile(r"<tr\b([^>]*)>(.*?)</tr>", re.S | re.I)
CELL = re.compile(r"<td\b[^>]*>(.*?)</td>", re.S | re.I)
DRUG_ID = re.compile(r'data-drug-id="(\d+)"')


def cell_text(raw):
    return " ".join(html.unescape(re.sub(r"<!--.*?-->|<[^>]+>", " ", raw, flags=re.S)).split())


def parse_lndi_page(body):
    """Drug rows of an index page. A row has 7 cells: ATC, name, B/G,
    ingredients ("Paracetamol - 500mg, ..."), dosage, form and price
    ("470,345 ل.ل", or empty). Both the 2026-12 page and the older one have
    this layout; header rows and the details window's table are skipped."""
    rows = []
    for attributes, row_html in ROW.findall(body):
        cells = [cell_text(c) for c in CELL.findall(row_html)]
        if len(cells) != 7:
            continue
        atc, name, brand_generic, ingredients, dosage, form, price = cells
        if not name:
            continue
        price_digits = re.sub(r"[^0-9]", "", price)
        drug_id = DRUG_ID.search(attributes)
        rows.append({
            "lndi_id": drug_id[1] if drug_id else "",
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
    """Highest page number the paging links point to (?page=N, or the old
    /page:N/)."""
    pages = [int(p) for p in re.findall(r"[?&;]page=(\d+)|/page:(\d+)/", body) for p in p if p]
    pages = [p for p in pages if p <= MAX_LNDI_PAGES]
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


def set_output(**values):
    """Passes results to later GitHub Actions steps (run by update_moph_dataset.py)."""
    target = os.environ.get("GITHUB_OUTPUT")
    if target:
        with open(target, "a", encoding="utf-8") as handle:
            for key, value in values.items():
                handle.write(f"{key}={value}\n")


def load_lndi(cache_dir, delay):
    """(LNDI rows, status). Status is "ok", "partial" (some pages could not be
    read; their drugs fall back to the previous list) or "unreadable" (rows is
    then [])."""
    os.makedirs(cache_dir, exist_ok=True)
    try:
        first, url = fetch_lndi_page(1, cache_dir, delay)
    except Exception as error:
        print(f"::warning::Could not read the MOPH drug index (LNDI) at {LNDI_AJAX_URL.format(page=1)}: "
              f"{error}. Ingredients are carried over from the previous list.", file=sys.stderr)
        return [], "unreadable"
    rows = parse_lndi_page(first)
    if not rows:
        print(f"::warning::The MOPH drug index (LNDI) page {url or LNDI_VIEW_URL} has no drug table the "
              f"script can read ({describe_page(first)}). MOPH changed the page or turned the request away; "
              "update parse_lndi_page() and LNDI_AJAX_URL in tools/build_medicine_dataset.py. Ingredients are "
              "carried over from the previous list, so new registrations get none until then.", file=sys.stderr)
        return [], "unreadable"
    total = last_page(first)
    print(f"LNDI page 1/{total}: {len(rows)} rows ({url})", file=sys.stderr)
    missing = []
    for page in range(2, total + 1):
        try:
            body, _ = fetch_lndi_page(page, cache_dir, delay)
        except Exception as error:
            body = ""
            print(f"LNDI page {page} failed: {error}", file=sys.stderr)
        page_rows = parse_lndi_page(body)
        if not page_rows:
            # One more try after a pause: a busy server, not a changed page.
            time.sleep(max(delay, 1.0) * 5)
            try:
                body, _ = fetch_lndi_page(page, cache_dir, delay)
            except Exception:
                body = ""
            page_rows = parse_lndi_page(body)
        if not page_rows:
            missing.append(page)
        rows.extend(page_rows)
        if page % 25 == 0 or page == total:
            print(f"LNDI page {page}/{total}: {len(rows)} rows", file=sys.stderr)

    # The same drug can show on two pages if the list shifts while it is read.
    seen, unique = set(), []
    for row in rows:
        key = row["lndi_id"] or (row["atc"], row["name"], row["ingredients"], row["dosage"], row["form"], row["price"])
        if key not in seen:
            seen.add(key)
            unique.append(row)
    if missing:
        print(f"::warning::{len(missing)} of {total} MOPH drug index (LNDI) pages could not be read "
              f"(pages {', '.join(map(str, missing[:20]))}{'…' if len(missing) > 20 else ''}). Their drugs keep "
              "the previous list's ingredients.", file=sys.stderr)
        return unique, "partial"
    return unique, "ok"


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
    parser.add_argument("--delay", type=float, default=1.0)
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

    lndi, lndi_status = load_lndi(args.cache_dir, args.delay)
    previous = load_previous(args.previous)
    # Lets the workflow flag the run after the new prices are published.
    set_output(lndi_rows=len(lndi), lndi_status=lndi_status)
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
