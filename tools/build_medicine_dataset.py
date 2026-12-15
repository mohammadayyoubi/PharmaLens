"""Builds assets/medicines/lebanon_medicine_prices.csv from the MOPH drug index.

Since December 2026 MOPH publishes its medicine list as one page,
"الدليل الوطني للأدوية المسجّلة في لبنان" (LNDI_VIEW_URL), instead of the
"Drugs Public Price List" spreadsheet it had before. The page's table pages
through LNDI_AJAX_URL (?page=N, 16 drugs a page, ~375 pages); each row has the
ATC code, name, brand or generic, ingredients ("Paracetamol - 500mg, ..."),
dosage, form and public price in LBP.

The table has no MOPH code, registration number, pack, manufacturer, agent or
country (only the drug's details window has those, loaded by a script whose
address is not known yet). So each drug is matched to the previous list
(--previous, the committed CSV by default):
  1. by the page's own drug id (the lndi_id column, once a list has it), when
     that id still names the same drug (MOPH renumbers the ids when it
     reloads its table; then this step is skipped),
  2. by name and price, then name and dosage, then name alone when the drugs
     of that name pair up one to one (packs keep their price order),
and keeps that row's MOPH code and those columns. A drug that matches nothing
is new: its medicine_id is "L" plus the page's drug id, and those columns stay
empty. A previous drug the page no longer lists is dropped. A drug the page
lists without a price is left out, as the old price list did with medicines
that are not marketed.

Usage:
  python tools/build_medicine_dataset.py [--cache-dir .moph_cache] [--delay 1.0]
      [--previous old.csv] [--output new.csv]

The pages are cached in --cache-dir so re-runs do not hit the MOPH server
again. Keep --delay polite; the script reads every page.
"""

import argparse
import csv
import datetime
import hashlib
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
# Columns the page does not have, kept from the previous list's row for the
# same drug.
KEPT_COLUMNS = ("registration_number", "pack", "company", "agent", "country")
# More ids than this naming another drug than before means MOPH renumbered its
# drug index (see match_previous); a few are a renamed drug.
RENUMBERED_MIN = 10
RENUMBERED_SHARE = 0.02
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
    """The previous list's rows, in file order, one per MOPH code; [] when
    there is none."""
    try:
        with open(path, encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle))
    except OSError:
        return []
    seen, unique = set(), []
    for row in rows:
        code = row.get("medicine_id")
        if code and code not in seen:
            seen.add(code)
            unique.append(row)
    return unique


def ingredient_key(text):
    return tuple(sorted(norm(name) for name in split_ingredients(text) if norm(name)))


def old_ingredient_key(row):
    names = (row.get("active_ingredients") or "").split("|")
    return tuple(sorted(norm(name) for name in names if norm(name)))


def price_of(value):
    digits = re.sub(r"[^0-9]", "", str(value or "").split(".")[0])
    return int(digits) if digits else None


def match_previous(drugs, previous):
    """{index of drug in drugs: previous row}. See the module docstring."""
    matched, used = {}, set()

    def free_old(rows):
        return [r for r in rows if id(r) not in used]

    def link(i, row):
        matched[i] = row
        used.add(id(row))

    def same_ingredients(drug, old):
        old_key = old_ingredient_key(old)
        return not old_key or old_key == ingredient_key(drug["ingredients"])

    # The page's drug id is its place in the table (ATC, then name), not a
    # fixed id: when MOPH reloads the table, a drug added in the middle moves
    # every drug after it to another number (2026-12-14: 24 new drugs, and a
    # third of the list took another drug's code and price). So an id is only
    # trusted for the drug it named before (same name and ingredients; the
    # price may change). When many ids name another drug, MOPH renumbered the
    # table and no id is trusted this run: two packs of one brand can swap
    # numbers and still look alike.
    by_lndi = {r["lndi_id"]: r for r in previous if r.get("lndi_id")}
    by_id, moved = [], 0
    for i, drug in enumerate(drugs):
        old = by_lndi.get(drug["lndi_id"]) if drug["lndi_id"] else None
        if old is None:
            continue
        if norm(drug["name"]) == norm(old.get("brand_name")) and same_ingredients(drug, old):
            by_id.append((i, old))
        else:
            moved += 1
    if moved > max(RENUMBERED_MIN, RENUMBERED_SHARE * (len(by_id) + moved)):
        print(f"::warning::{moved} of {len(by_id) + moved} MOPH drug ids now name another drug: MOPH renumbered "
              "its drug index, so drugs were matched by name and price instead of by id.", file=sys.stderr)
        by_id = []
    for i, old in by_id:
        if id(old) not in used:
            link(i, old)

    keys = (
        (lambda d: (norm(d["name"]), d["price"]), lambda r: (norm(r["brand_name"]), price_of(r["official_price_lbp"]))),
        (lambda d: (norm(d["name"]), norm(d["dosage"])), lambda r: (norm(r["brand_name"]), norm(r["strength"]))),
        (lambda d: norm(d["name"]), lambda r: norm(r["brand_name"])),
    )
    for drug_key, old_key in keys:
        new_groups, old_groups = {}, {}
        for i, drug in enumerate(drugs):
            if i not in matched:
                new_groups.setdefault(drug_key(drug), []).append(i)
        for row in free_old(previous):
            old_groups.setdefault(old_key(row), []).append(row)
        for key, indexes in new_groups.items():
            olds = old_groups.get(key, [])
            if not olds or len(olds) != len(indexes):
                continue
            # Equal counts pair up in price order: a brand's packs keep their
            # order when MOPH reprices them.
            indexes = sorted(indexes, key=lambda i: (drugs[i]["price"] or 0, drugs[i]["lndi_id"]))
            olds = sorted(olds, key=lambda r: (price_of(r["official_price_lbp"]) or 0, r["medicine_id"]))
            if all(same_ingredients(drugs[i], old) for i, old in zip(indexes, olds)):
                for i, old in zip(indexes, olds):
                    link(i, old)
    return matched


def new_id(drug):
    if drug["lndi_id"]:
        return f"L{drug['lndi_id']}"
    text = "|".join(str(drug[k]) for k in ("name", "ingredients", "dosage", "form", "price"))
    return "L" + hashlib.sha1(text.encode("utf-8")).hexdigest()[:10]


def build_rows(drugs, previous, today):
    """(output rows, counts). drugs are parsed index rows; previous is
    load_previous(); today is the ISO date put on a list that changed."""
    priced = [d for d in drugs if d["price"]]
    matched = match_previous(priced, previous)
    rows, seen_ids = [], set()
    for i, drug in enumerate(priced):
        old = matched.get(i)
        ingredients = split_ingredients(drug["ingredients"])
        medicine_id = old["medicine_id"] if old else new_id(drug)
        if medicine_id in seen_ids:  # the page listed the same drug twice
            continue
        seen_ids.add(medicine_id)
        row = {
            "medicine_id": medicine_id,
            "brand_name": drug["name"],
            "generic_name": " + ".join(ingredients),
            # The app splits list fields on "|" (commas appear inside names).
            "active_ingredients": " | ".join(ingredients),
            "atc_code": drug["atc"],
            "brand_generic": drug["brand_generic"],
            "strength": drug["dosage"],
            "form": drug["form"],
            "official_price_lbp": drug["price"],
            "currency": "LBP",
            "last_updated": "",
            "lndi_id": drug["lndi_id"],
        }
        for column in KEPT_COLUMNS:
            row[column] = (old or {}).get(column, "")
        rows.append(row)

    def content(row):
        return tuple(str(row.get(c) or "") for c in COLUMNS if c != "last_updated")

    unchanged = sorted(map(content, rows)) == sorted(map(content, previous))
    dates = [r.get("last_updated") for r in previous if r.get("last_updated")]
    list_date = max(set(dates), key=dates.count) if unchanged and dates else today
    for row in rows:
        row["last_updated"] = list_date
    counts = {"drugs": len(drugs), "unpriced": len(drugs) - len(priced), "matched": len(matched),
              "new": len(priced) - len(matched)}
    return rows, counts


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--cache-dir", default=".moph_cache")
    parser.add_argument("--delay", type=float, default=1.0)
    parser.add_argument("--output", default=OUTPUT)
    parser.add_argument("--previous", default=OUTPUT,
                        help="last list, whose MOPH codes, packs and companies are kept for the same drugs")
    args = parser.parse_args()

    drugs, status = load_lndi(args.cache_dir, args.delay)
    set_output(lndi_rows=len(drugs), lndi_status=status)
    if status != "ok":
        # A missing page would look like its drugs were withdrawn.
        raise SystemExit(f"The MOPH drug index could not be read completely ({status}); nothing was built.")

    today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    rows, counts = build_rows(drugs, load_previous(args.previous), today)
    with open(args.output, "w", encoding="utf-8", newline="") as handle:
        # "\n" on every OS: the default "\r\n" made a rebuild on Linux (GitHub
        # Actions) look like every line changed.
        writer = csv.DictWriter(handle, fieldnames=COLUMNS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)

    print(f"Wrote {len(rows)} medicines to {args.output}: {counts['matched']} kept their MOPH code, "
          f"{counts['new']} are new; {counts['unpriced']} of {counts['drugs']} drugs on the page have no "
          "price and were left out.", file=sys.stderr)


if __name__ == "__main__":
    main()
