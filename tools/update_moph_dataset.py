"""Finds MOPH's newest Drugs Public Price List sheet, rebuilds the app's
medicine list from it and republishes the list when anything changed.

Run by .github/workflows/update-moph-prices.yml every 6 hours; it can also be
run by hand:

  pip install xlrd openpyxl
  python tools/update_moph_dataset.py                       # rebuild and publish if the list changed
  python tools/update_moph_dataset.py --xls sheet.xls       # use a sheet you downloaded yourself
  python tools/update_moph_dataset.py --allow-price-jumps   # accept a large repricing

Sources (checked 2026-12-16): MOPH publishes the price sheets on its
"مؤشر أسعار الأدوية 2026" page (PRICE_LIST_URLS), newest first, e.g.
"لائحة أسعار مبيع الأدوية من العموم معّدلة بتاريخ 14/12/2026" ->
webmarketed20261203-14-12-2026.xls. The sheet is the list: MOPH code, pack,
companies and price. The drug index page adds ingredients and ATC codes (see
tools/build_medicine_dataset.py). Both showed the same prices on 2026-12-14.

The newest sheet is the "marketed" one (never "non marketed" or "primary")
with the latest date in its address; its file name carries the list date and
the day it was amended (webmarketed20261203-14-12-2026 -> 3 and 14 Dec).
A sheet whose address has no date is dated by the server's Last-Modified.
If MOPH starts a new page for a new year, the run fails saying no sheet was
found; put the new page's address first in PRICE_LIST_URLS.

Writes, next to the CSV, lebanon_medicine_prices.json: a small manifest the app
downloads first to find out whether the CSV changed. The CSV is only replaced
when the new build passes sanity checks, so a broken sheet can never reach
users; a failed run leaves the list as it was (GitHub emails the maintainer).

Every rebuild reports what changed against the committed list: medicines that
are new, removed, repriced, or whose details (ingredients, ATC, form, ...)
changed. The counts go in the commit message and the GitHub run summary.

The manifest always moves forward for the app: a changed list gets a
`published` date (the day it was read) no older than the current one and a
new `version`, which is all that installed apps compare
(MophDatasetManifest.isNewerThan).
"""

import argparse
import csv
import datetime
import email.utils
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import build_medicine_dataset as builder  # noqa: E402

# The page that lists the price sheets, tried in order. The first is the
# address MOPH's menu used in December 2026.
PRICE_LIST_URLS = (
    "https://moph.gov.lb/view/1243/"
    "%D9%85%D9%88%D8%B4%D8%B1-%D8%A7%D8%B3%D8%B9%D8%A7%D8%B1-%D8%A7%D9%84%D8%A7%D8%AF%D9%88%D9%8A%D9%87-2026",
    "https://www.moph.gov.lb/Pages/1236/1243/"
    "%D9%85%D9%88%D8%B4%D8%B1-%D8%A7%D8%B3%D8%B9%D8%A7%D8%B1-%D8%A7%D9%84%D8%A7%D8%AF%D9%88%D9%8A%D9%87-2026",
)
PRICE_LIST_URL = PRICE_LIST_URLS[0]

# Every spreadsheet link on the page, with its text.
SPREADSHEET_LINK = re.compile(
    r'<a\b[^>]*?\bhref="(?P<href>[^"]+?\.xlsx?(?:\?[^"]*)?)"[^>]*>(?P<text>.*?)</a>', re.I | re.S)
# Dates in a file's address, in the orders MOPH has used or plausibly could.
PATH_DATES = (
    re.compile(r"(?<!\d)(?P<y>20\d{2})(?P<m>\d{2})(?P<d>\d{2})(?!\d)"),                  # 20261203
    re.compile(r"(?<!\d)(?P<y>20\d{2})[-._ ](?P<m>\d{1,2})[-._ ](?P<d>\d{1,2})(?!\d)"),   # 2026-12-14
    re.compile(r"(?<!\d)(?P<d>\d{1,2})[-._ ](?P<m>\d{1,2})[-._ ](?P<y>20\d{2})(?!\d)"),   # 14-12-2026
)
OLDEST_PLAUSIBLE = datetime.date(2015, 1, 1)


def http_get(url, timeout=120):
    request = urllib.request.Request(url, headers={"User-Agent": builder.USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def http_last_modified(url):
    """The upload time the server reports for a file, or None."""
    request = urllib.request.Request(url, method="HEAD", headers={"User-Agent": builder.USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return email.utils.parsedate_to_datetime(response.headers["Last-Modified"]).date()
    except Exception:  # a failed HEAD only loses a hint
        return None


def path_dates(url, today):
    path = urllib.parse.unquote(urllib.parse.urlparse(url).path)
    dates = set()
    for pattern in PATH_DATES:
        for match in pattern.finditer(path):
            try:
                date = datetime.date(int(match["y"]), int(match["m"]), int(match["d"]))
            except ValueError:
                continue
            if OLDEST_PLAUSIBLE <= date <= today + datetime.timedelta(days=1):
                dates.add(date)
    return dates


def classify(file_name):
    """marketed (the price list), non_marketed, primary or unknown."""
    name = file_name.lower()
    if re.search(r"non[\s_-]*marketed", name):
        return "non_marketed"
    if "marketed" in name:
        return "marketed"
    if "primary" in name:
        return "primary"
    return "unknown"


def find_sheet(page, base_url, last_modified=http_last_modified, today=None):
    """The newest marketed-drugs price sheet linked from the page: {"url",
    "file", "release" (date)}, or None when the page links none."""
    today = today or datetime.date.today()
    sheets, seen = [], set()
    for order, match in enumerate(SPREADSHEET_LINK.finditer(page)):
        url = urllib.parse.urljoin(base_url, html.unescape(match["href"]).strip())
        file_name = urllib.parse.unquote(urllib.parse.urlparse(url).path.rsplit("/", 1)[-1])
        if url in seen or classify(file_name) != "marketed":
            continue
        seen.add(url)
        dates = path_dates(url, today)
        release = max(dates) if dates else last_modified(url)
        if release:
            sheets.append({"url": url, "file": file_name, "release": release, "order": order})
    if not sheets:
        return None
    # Same date: the one listed first (the page lists the newest first).
    return min(sheets, key=lambda sheet: (-sheet["release"].toordinal(), sheet["order"]))


def latest_sheet():
    """The newest sheet on the first price list page that links one."""
    tried = []
    for url in PRICE_LIST_URLS:
        try:
            page = http_get(url).decode("utf-8", errors="replace")
        except Exception as error:
            tried.append(f"{url}: {error}")
            continue
        sheet = find_sheet(page, url)
        if sheet:
            print(f"Newest price sheet: {sheet['file']} ({sheet['release'].isoformat()}) on {url}", file=sys.stderr)
            return sheet
        tried.append(f"{url}: no marketed-drugs sheet ({builder.describe_page(page)})")
    raise SystemExit("No MOPH price sheet found. MOPH may have moved it to a new page (a new year's page?); "
                     "put that page first in PRICE_LIST_URLS in tools/update_moph_dataset.py. Tried: "
                     + " | ".join(tried))


def download_sheet(sheet, folder):
    data = http_get(sheet["url"], timeout=300)
    if not data.startswith((b"PK", b"\xd0\xcf\x11\xe0")):
        raise SystemExit(f"{sheet['url']} is not an Excel file ({len(data)} bytes, starts {data[:40]!r}); "
                         "MOPH returned an error page. The list was not changed.")
    path = os.path.join(folder, re.sub(r"[^\w.-]", "_", sheet["file"]))
    with open(path, "wb") as handle:
        handle.write(data)
    return path

CSV_PATH = os.path.join(ROOT, "assets", "medicines", "lebanon_medicine_prices.csv")
MANIFEST_PATH = os.path.join(ROOT, "assets", "medicines", "lebanon_medicine_prices.json")


def read_manifest():
    try:
        with open(MANIFEST_PATH, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


def write_manifest(manifest):
    with open(MANIFEST_PATH, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(manifest, handle, indent=2)
        handle.write("\n")


def summarize(csv_path):
    with open(csv_path, encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    # The app keeps one product per MOPH code; count the same way so it can
    # verify a download against "rows".
    unique = {}
    for index, row in enumerate(rows):
        unique.setdefault(row.get("medicine_id") or f"row{index}", row)
    rows = list(unique.values())
    with_ingredients = sum(1 for row in rows if row.get("active_ingredients"))
    dates = [row["last_updated"] for row in rows if row.get("last_updated")]
    list_date = max(set(dates), key=dates.count) if dates else ""
    return len(rows), with_ingredients, list_date


def price_problems(old_path, new_path):
    """A column shift or a broken sheet shows up as many prices changing by a
    large factor at once. Real repricings move a minority of products. The
    message names a few, so the log shows whether MOPH repriced or the list
    was misread (another drug's price under a code)."""
    def prices(path):
        try:
            with open(path, encoding="utf-8", newline="") as handle:
                return {
                    row["medicine_id"]: (float(row["official_price_lbp"]), row.get("brand_name") or "")
                    for row in csv.DictReader(handle)
                    if row.get("medicine_id") and (row.get("official_price_lbp") or "").replace(".", "", 1).isdigit()
                }
        except OSError:
            return {}

    old, new = prices(old_path), prices(new_path)
    common = [code for code in new if code in old and old[code][0] > 0 and new[code][0] > 0]
    if len(common) < 500:
        return []
    jumps = [code for code in common if not (1 / 3 <= new[code][0] / old[code][0] <= 3)]
    if len(jumps) / len(common) > 0.15:
        examples = ", ".join(
            f"{code} {old[code][1]} {int(old[code][0]):,} -> "
            + (f"{new[code][1]} " if new[code][1] != old[code][1] else "")
            + f"{int(new[code][0]):,}"
            for code in jumps[:5])
        return [f"{len(jumps)} of {len(common)} prices changed more than threefold, e.g. {examples} "
                "(if MOPH really repriced, rerun with --allow-price-jumps)"]
    return []


def read_normalized(path):
    """File text with line endings unified, or None if it does not exist."""
    try:
        with open(path, encoding="utf-8", newline="") as handle:
            return handle.read().replace("\r\n", "\n")
    except OSError:
        return None


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def set_output(**values):
    """Passes results to later GitHub Actions steps."""
    target = os.environ.get("GITHUB_OUTPUT")
    for key, value in values.items():
        print(f"{key}={value}")
        if target:
            with open(target, "a", encoding="utf-8") as handle:
                handle.write(f"{key}={value}\n")


# Columns compared for "details changed". Price is reported on its own;
# last_updated moves with every sheet and says nothing about the medicine.
DETAIL_COLUMNS = (
    "registration_number", "brand_name", "generic_name", "active_ingredients", "atc_code",
    "brand_generic", "strength", "form", "pack", "company", "agent", "country",
)
REPORT_EXAMPLES = 20


def read_rows(path):
    """Rows by MOPH code (the first row of a code, as the app keeps it)."""
    try:
        with open(path, encoding="utf-8", newline="") as handle:
            rows = {}
            for row in csv.DictReader(handle):
                code = row.get("medicine_id")
                if code:
                    rows.setdefault(code, row)
            return rows
    except OSError:
        return {}


def compare_lists(old_path, new_path):
    """What changed between two lists, by MOPH code: {"added": [row],
    "removed": [row], "repriced": [(old, new)], "details": [(old, new, [column])]}."""
    old, new = read_rows(old_path), read_rows(new_path)
    changes = {"added": [], "removed": [], "repriced": [], "details": []}
    for code, row in new.items():
        before = old.get(code)
        if before is None:
            changes["added"].append(row)
            continue
        if (before.get("official_price_lbp") or "") != (row.get("official_price_lbp") or ""):
            changes["repriced"].append((before, row))
        columns = [c for c in DETAIL_COLUMNS if (before.get(c) or "") != (row.get(c) or "")]
        if columns:
            changes["details"].append((before, row, columns))
    changes["removed"] = [row for code, row in old.items() if code not in new]
    return changes


def change_counts(changes):
    return (f"{len(changes['added'])} new, {len(changes['removed'])} removed, "
            f"{len(changes['repriced'])} repriced, {len(changes['details'])} with changed details")


def change_report(changes):
    """Markdown for the GitHub run summary."""
    def name(row):
        parts = [row.get("brand_name", ""), row.get("strength", ""), row.get("form", "")]
        return f"{' '.join(p for p in parts if p)} (code {row.get('medicine_id', '')})"

    def price(value):
        return f"{int(float(value)):,} LBP" if (value or "").replace(".", "", 1).isdigit() else "no price"

    sections = [
        ("New medicines", [name(r) for r in changes["added"]]),
        ("Removed medicines", [name(r) for r in changes["removed"]]),
        ("Price changes", [f"{name(n)}: {price(o.get('official_price_lbp'))} → {price(n.get('official_price_lbp'))}"
                           for o, n in changes["repriced"]]),
        ("Changed details", [f"{name(n)}: " + "; ".join(
            f"{c} {o.get(c) or '(empty)'!r} → {n.get(c) or '(empty)'!r}" for c in cols)
            for o, n, cols in changes["details"]]),
    ]
    lines = [f"### MOPH list changes: {change_counts(changes)}", ""]
    for title, items in sections:
        if not items:
            continue
        lines.append(f"**{title} ({len(items)})**")
        lines += [f"- {item}" for item in items[:REPORT_EXAMPLES]]
        if len(items) > REPORT_EXAMPLES:
            lines.append(f"- … and {len(items) - REPORT_EXAMPLES} more")
        lines.append("")
    return "\n".join(lines)


def publish_report(changes):
    """Prints the change report and adds it to the GitHub run summary."""
    report = change_report(changes)
    print(report, file=sys.stderr)
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if target:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(report + "\n")


def unchanged(current, message):
    print(message, file=sys.stderr)
    set_output(changed="false", version=current.get("version", ""), message="")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--allow-price-jumps", action="store_true",
                        help="accept a list where many prices changed more than threefold")
    parser.add_argument("--delay", type=float, default=1.0, help="seconds between page requests")
    parser.add_argument("--xls", help="build from this price sheet instead of downloading the newest one")
    args = parser.parse_args()

    current = read_manifest()
    work = tempfile.mkdtemp(prefix="moph_")
    try:
        if args.xls:
            sheet = {"file": os.path.basename(args.xls), "url": "", "release": None}
            sheet_path = args.xls
        else:
            sheet = latest_sheet()
            sheet_path = download_sheet(sheet, work)
        new_csv = os.path.join(work, "lebanon_medicine_prices.csv")
        # A fresh page cache on every run.
        subprocess.run(
            [sys.executable, os.path.join(ROOT, "tools", "build_medicine_dataset.py"),
             "--xls", sheet_path, "--cache-dir", os.path.join(work, "lndi"), "--delay", str(args.delay),
             "--output", new_csv, "--previous", CSV_PATH],
            check=True,
        )

        rows, with_ingredients, list_date = summarize(new_csv)
        previous_rows = int(current.get("rows") or 0)

        # Refuse obviously broken builds rather than shipping them to users.
        problems = []
        if rows < 1000:
            problems.append(f"only {rows} medicines")
        if previous_rows and rows < previous_rows * 0.8:
            problems.append(f"{rows} medicines, down from {previous_rows}")
        if rows and with_ingredients / rows < 0.9:
            problems.append(f"only {with_ingredients}/{rows} medicines have ingredients")
        if not args.allow_price_jumps:
            problems += price_problems(CSV_PATH, new_csv)
        if problems:
            raise SystemExit("New list rejected: " + "; ".join(problems))

        if read_normalized(new_csv) == read_normalized(CSV_PATH):
            unchanged(current, "The MOPH list has not changed; nothing to commit.")
            return

        changes = compare_lists(CSV_PATH, new_csv)
        publish_report(changes)
        shutil.copyfile(new_csv, CSV_PATH)
    finally:
        shutil.rmtree(work, ignore_errors=True)

    csv_sha256 = sha256_file(CSV_PATH)
    # Installed apps take a manifest when its `published` is later, or equal
    # with a different version and a later generated_at. Never go backwards,
    # and make the version unique to this content.
    today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    published = max(today, current.get("published", ""))
    manifest = {
        "version": f"{published}_{os.path.splitext(sheet['file'])[0]}_{csv_sha256[:8]}",
        "list_date": list_date or published,
        "published": published,
        "rows": rows,
        "with_ingredients": with_ingredients,
        "sha256": csv_sha256,
        "generated_at": datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat(),
        "source_file": sheet["file"],
        "source_url": sheet["url"] or PRICE_LIST_URL,
        "ingredients_url": builder.LNDI_VIEW_URL,
    }
    write_manifest(manifest)

    print(f"Updated to {manifest['version']}: {rows} medicines, {with_ingredients} with ingredients.", file=sys.stderr)
    set_output(changed="true", version=manifest["version"],
               message=f"data: MOPH list {manifest['version']} ({change_counts(changes)})")


if __name__ == "__main__":
    main()
