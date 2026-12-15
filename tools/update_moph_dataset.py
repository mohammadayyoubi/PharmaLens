"""Reads the MOPH drug index page and republishes the app's medicine list
when anything on it changed.

Run by .github/workflows/update-moph-prices.yml every 6 hours; it can also be
run by hand:

  python tools/update_moph_dataset.py                       # rebuild and publish if the list changed
  python tools/update_moph_dataset.py --allow-price-jumps   # accept a large repricing

Since December 2026 MOPH publishes medicines, prices and ingredients on one
page (see tools/build_medicine_dataset.py) instead of the "Drugs Public Price
List" spreadsheet. Every run reads the whole page, builds the list and
compares it with the committed one. If nothing changed, nothing is written.

Writes, next to the CSV, lebanon_medicine_prices.json: a small manifest the app
downloads first to find out whether the CSV changed. The CSV is only replaced
when the new build passes sanity checks, so a broken page can never reach
users. If the page cannot be read completely, the run fails (GitHub emails
the maintainer) and the list stays as it was.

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
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import build_medicine_dataset as builder  # noqa: E402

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
    args = parser.parse_args()

    current = read_manifest()
    work = tempfile.mkdtemp(prefix="moph_")
    try:
        new_csv = os.path.join(work, "lebanon_medicine_prices.csv")
        # A fresh page cache on every run.
        subprocess.run(
            [sys.executable, os.path.join(ROOT, "tools", "build_medicine_dataset.py"),
             "--cache-dir", os.path.join(work, "lndi"), "--delay", str(args.delay),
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
        "version": f"{published}_moph-index_{csv_sha256[:8]}",
        "list_date": list_date or published,
        "published": published,
        "rows": rows,
        "with_ingredients": with_ingredients,
        "sha256": csv_sha256,
        "generated_at": datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat(),
        "source_url": builder.LNDI_VIEW_URL,
    }
    write_manifest(manifest)

    print(f"Updated to {manifest['version']}: {rows} medicines, {with_ingredients} with ingredients.", file=sys.stderr)
    set_output(changed="true", version=manifest["version"],
               message=f"data: MOPH list {manifest['version']} ({change_counts(changes)})")


if __name__ == "__main__":
    main()
