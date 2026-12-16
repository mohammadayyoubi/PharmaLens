"""Builds assets/medicines/lebanon_medicine_prices.csv from two MOPH sources.

  1. The Drugs Public Price List sheet (--xls), which update_moph_dataset.py
     downloads from the "مؤشر أسعار الأدوية" page (newest marketed-drugs
     sheet, e.g. webmarketed20261203-14-12-2026.xls). It gives every row of
     the list: MOPH code, registration number, brand, strength, pack, form,
     agent, manufacturer, country and public price. The MOPH code is the
     list's key, so a code always stays on its own medicine.
  2. The drug index page "الدليل الوطني للأدوية المسجّلة في لبنان"
     (LNDI_VIEW_URL), whose table pages through LNDI_AJAX_URL (?page=N, 16
     drugs a page). It gives what the sheet lacks: ATC code, brand/generic
     and active ingredients.

A sheet row takes the index drug with the same brand and price (both lists
show the same prices; the index rounds to whole pounds, so 1 LBP either way
counts), then the same brand and dosage, then the brand alone, when those
drugs all have the same ingredients. The index's own drug ids are NOT used to
match: they are the drug's place in a table sorted by ATC and name, and they
shift whenever MOPH adds a drug (2026-12-14). A row no index drug matches
keeps the ingredients the previous list (--previous) had for the same MOPH
code and brand. If the index cannot be read, every row does that and the run
says so in a ::warning::.

Usage:
  pip install xlrd openpyxl
  python tools/build_medicine_dataset.py --xls path/to/webmarketed.xls \
      [--cache-dir .moph_cache] [--delay 1.0] [--previous old.csv]

The index pages are cached in --cache-dir so re-runs do not hit the MOPH
server again. Keep --delay polite; the script reads every page (~377).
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

# The drug index page (2026-12 site) and the address its table pages through.
LNDI_VIEW_URL = ("https://www.moph.gov.lb/view/20121/"
                 + urllib.parse.quote("الدليل-الوطني-للأدوية-المسجّلة-في-لبنان-20000"))
LNDI_AJAX_URL = "https://www.moph.gov.lb/drugs-ajax/search?page={page}"
LNDI_URL = LNDI_VIEW_URL
OUTPUT = os.path.join(os.path.dirname(__file__), "..", "assets", "medicines", "lebanon_medicine_prices.csv")
# A browser-like agent, which the MOPH server accepts.
USER_AGENT = "Mozilla/5.0 (PharmaLens dataset builder)"
# Columns that come from the drug index, carried over from the previous list
# for a row the index does not match.
INDEX_COLUMNS = ("generic_name", "active_ingredients", "atc_code", "brand_generic")
# Sheet columns the build cannot do without.
REQUIRED_COLUMNS = ("Code", "Brand name", "Public Price LL")
# More pages than this means the paging links were misread.
MAX_LNDI_PAGES = 2000

COLUMNS = [
    "medicine_id", "registration_number", "brand_name", "generic_name",
    "active_ingredients", "atc_code", "brand_generic", "strength", "form",
    "pack", "company", "agent", "country", "official_price_lbp", "currency",
    "last_updated", "lndi_id",
]
# "source", "source_url" and "notes" were dropped in 2026-10: they were the
# same on every row (or repeated other columns) and made up two thirds of the
# file every phone downloads. The app links to the MOPH page itself.
# last_updated is the day this list last changed (the app shows it as the
# list's date); a rebuild with no change keeps the previous day.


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
    """(index rows, status). Status is "ok", "partial" (some pages could not
    be read) or "unreadable" (rows is then []). Only "ok" is built: a missing
    page would look like its drugs were withdrawn."""
    os.makedirs(cache_dir, exist_ok=True)
    try:
        first, url = fetch_lndi_page(1, cache_dir, delay)
    except Exception as error:
        print(f"::warning::Could not read the MOPH drug index (LNDI) at {LNDI_AJAX_URL.format(page=1)}: "
              f"{error}. The list was not changed.", file=sys.stderr)
        return [], "unreadable"
    rows = parse_lndi_page(first)
    if not rows:
        print(f"::warning::The MOPH drug index (LNDI) page {url or LNDI_VIEW_URL} has no drug table the "
              f"script can read ({describe_page(first)}). MOPH changed the page or turned the request away; "
              "update parse_lndi_page() and LNDI_AJAX_URL in tools/build_medicine_dataset.py. The list was not "
              "changed.", file=sys.stderr)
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
              f"(pages {', '.join(map(str, missing[:20]))}{'…' if len(missing) > 20 else ''}), so the list was not "
              "changed; the next run tries again.", file=sys.stderr)
        return unique, "partial"
    return unique, "ok"


def load_previous(path):
    """The previous list's rows by MOPH code (the first row of a code); {} when
    there is none."""
    try:
        with open(path, encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle))
    except OSError:
        return {}
    previous = {}
    for row in rows:
        if row.get("medicine_id"):
            previous.setdefault(row["medicine_id"], row)
    return previous


def read_sheet(path):
    """(header, data rows) of the first sheet of an .xls or .xlsx file. The
    format is read from the file itself, not its name: MOPH publishes both."""
    with open(path, "rb") as handle:
        magic = handle.read(8)
    if magic.startswith(b"PK"):  # .xlsx (a zip)
        import openpyxl

        book = openpyxl.load_workbook(path, read_only=True, data_only=True)
        rows = [["" if v is None else v for v in row] for row in book.worksheets[0].iter_rows(values_only=True)]
    elif magic.startswith(b"\xd0\xcf\x11\xe0"):  # .xls (BIFF)
        import xlrd

        sheet = xlrd.open_workbook(path).sheet_by_index(0)
        rows = [sheet.row_values(r) for r in range(sheet.nrows)]
    else:
        raise SystemExit(f"{path} is not an Excel file (starts with {magic!r}); MOPH may have returned an "
                         "error page.")
    if not rows:
        raise SystemExit(f"{path} is empty.")
    return [str(h).strip() for h in rows[0]], rows[1:]


def sheet_records(header, data_rows):
    """Sheet rows as {column: text}, without blank rows. Whole numbers lose
    their ".0"; line breaks inside cells become spaces (the app reads the CSV
    line by line)."""
    col = {name: index for index, name in enumerate(header)}
    missing = [name for name in REQUIRED_COLUMNS if name not in col]
    if missing:
        raise SystemExit(f"The MOPH sheet has no {', '.join(missing)} column; its columns are {header}. "
                         "MOPH changed the sheet layout: update build_medicine_dataset.py.")
    records = []
    for values in data_rows:
        values = list(values) + [""] * (len(header) - len(values))
        record = {}
        for name, index in col.items():
            value = values[index]
            if isinstance(value, float) and value.is_integer():
                value = int(value)
            record[name] = " ".join(str(value).split())
        # A number, or text such as "1,234,567.5" if MOPH ever formats it.
        price_text = re.sub(r"[^\d.]", "", str(values[col["Public Price LL"]]))
        try:
            record["price"] = int(round(float(price_text))) if price_text.strip(".") else None
        except ValueError:
            record["price"] = None
        if record["Brand name"] and record["Code"]:
            records.append(record)
    return records


def ingredient_key(text):
    return tuple(sorted(norm(name) for name in split_ingredients(text) if norm(name)))


def build_rows(sheet, drugs, previous, today):
    """(output rows, counts). sheet is sheet_records(); drugs are parsed index
    rows (may be []); previous is load_previous(); today is the ISO date put
    on a list that changed."""
    by_price, by_dosage, by_brand = {}, {}, {}
    for drug in drugs:
        brand = norm(drug["name"])
        if drug["price"]:
            by_price.setdefault((brand, drug["price"]), []).append(drug)
        by_dosage.setdefault((brand, norm(drug["dosage"])), []).append(drug)
        by_brand.setdefault(brand, []).append(drug)

    def pick(candidates, record):
        """The drug when every candidate has the same ingredients. Of several
        (a brand's cream and ointment at one price), the one with the sheet's
        form and strength."""
        if not candidates or len({ingredient_key(c["ingredients"]) for c in candidates}) != 1:
            return None
        for column, field in (("Form", "form"), ("Strength", "dosage")):
            wanted = norm(record.get(column))
            narrowed = [c for c in candidates if wanted and norm(c[field]) == wanted]
            candidates = narrowed or candidates
        return candidates[0]

    rows, seen = [], set()
    counts = {"sheet": len(sheet), "index": 0, "carried": 0, "without": 0, "unpriced": 0}
    for record in sheet:
        code = record["Code"]
        if code in seen:  # the sheet listed a code twice; the app keeps the first
            continue
        seen.add(code)
        brand, price = record["Brand name"], record["price"]
        key = norm(brand)
        match = None
        if price:
            candidates = by_price.get((key, price)) or (by_price.get((key, price - 1), [])
                                                        + by_price.get((key, price + 1), []))
            match = pick(candidates, record)
        if match is None:
            match = pick(by_dosage.get((key, norm(record.get("Strength"))), []), record)
        if match is None:
            match = pick(by_brand.get(key, []), record)

        row = {
            "medicine_id": code,
            "registration_number": record.get("Registration number", ""),
            "brand_name": brand,
            "strength": record.get("Strength", ""),
            "form": record.get("Form", ""),
            "pack": record.get("Presentation", ""),
            "company": record.get("Manufacturer", ""),
            "agent": record.get("Agent", ""),
            "country": record.get("Country", ""),
            "official_price_lbp": price if price is not None else "",
            "currency": "LBP",
            "last_updated": "",
            "lndi_id": "",
        }
        old = previous.get(code)
        if match is not None:
            ingredients = split_ingredients(match["ingredients"])
            row.update({
                "generic_name": " + ".join(ingredients),
                # The app splits list fields on "|" (commas appear inside names).
                "active_ingredients": " | ".join(ingredients),
                "atc_code": match["atc"],
                "brand_generic": match["brand_generic"],
                "lndi_id": match["lndi_id"],
            })
            # The sheet's own form first; the index's where the sheet has none.
            row["form"] = row["form"] or match["form"]
            row["strength"] = row["strength"] or match["dosage"]
            counts["index"] += 1
        elif old is not None and norm(old.get("brand_name")) == key and old.get("active_ingredients"):
            # Same code and brand: the ingredients the index gave last time.
            for column in INDEX_COLUMNS:
                row[column] = old.get(column, "")
            counts["carried"] += 1
        else:
            for column in INDEX_COLUMNS:
                row[column] = ""
            counts["without"] += 1
        if old is not None and norm(old.get("brand_name")) == key:
            row["form"] = row["form"] or old.get("form", "")
            row["strength"] = row["strength"] or old.get("strength", "")
        if price is None:
            counts["unpriced"] += 1
        rows.append(row)

    def content(row):
        # lndi_id is the index's row number, which moves with every added drug.
        return tuple(str(row.get(c) or "") for c in COLUMNS if c not in ("last_updated", "lndi_id"))

    old_rows = list(previous.values())
    unchanged = sorted(map(content, rows)) == sorted(map(content, old_rows))
    dates = [r.get("last_updated") for r in old_rows if r.get("last_updated")]
    list_date = max(set(dates), key=dates.count) if unchanged and dates else today
    for row in rows:
        row["last_updated"] = list_date
        if unchanged:
            row["lndi_id"] = previous[row["medicine_id"]].get("lndi_id", "")
    return rows, counts


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--xls", required=True, help="the MOPH Drugs Public Price List sheet (.xls or .xlsx)")
    parser.add_argument("--cache-dir", default=".moph_cache")
    parser.add_argument("--delay", type=float, default=1.0)
    parser.add_argument("--output", default=OUTPUT)
    parser.add_argument("--previous", default=OUTPUT,
                        help="last list, whose ingredients fill rows the drug index does not match")
    args = parser.parse_args()

    sheet = sheet_records(*read_sheet(args.xls))
    drugs, status = load_lndi(args.cache_dir, args.delay)
    set_output(lndi_rows=len(drugs), lndi_status=status)
    if status != "ok":
        print(f"::warning::The MOPH drug index was {status}; medicines it did not give keep the ingredients of "
              "the previous list. Prices and codes come from the price sheet and are complete.", file=sys.stderr)

    today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    rows, counts = build_rows(sheet, drugs, load_previous(args.previous), today)
    with open(args.output, "w", encoding="utf-8", newline="") as handle:
        # "\n" on every OS: the default "\r\n" made a rebuild on Linux (GitHub
        # Actions) look like every line changed.
        writer = csv.DictWriter(handle, fieldnames=COLUMNS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)

    print(f"Wrote {len(rows)} medicines to {args.output} from {counts['sheet']} sheet rows: ingredients from the "
          f"drug index for {counts['index']}, carried over from the previous list for {counts['carried']}, "
          f"none for {counts['without']}; {counts['unpriced']} without a price.", file=sys.stderr)


if __name__ == "__main__":
    main()
