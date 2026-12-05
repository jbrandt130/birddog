#!/usr/bin/env python3
"""
Repair mojibake in the Locations data: UTF-8 text that was read as cp1252,
e.g. "Wo\u00c5\u201ay\u00c5\u201e" in place of "Wo\u0142y\u0144" (Wolyn);
Cyrillic, Hebrew and Latin diacritics are all affected.

Each run of non-ASCII characters is turned back into bytes (cp1252, with the
five bytes cp1252 leaves undefined kept as C1 control characters) and decoded
as UTF-8. A run that does not decode is left alone, so text that is already
correct (a curly apostrophe, s-cedilla) is never touched.

Two targets:
  --xlsx PATH   repair a spreadsheet in place (keep a copy of the original:
                it is needed below)
  --local / --stage / --prod
                repair the Locations table of that NocoDB base. A few cells
                there lost bytes to U+FFFD on import and cannot be decoded;
                they are taken from the repaired spreadsheet (--source) when
                the damaged value matches the original spreadsheet
                (--original) apart from the lost bytes. Anything else that
                cannot be repaired stops the run before it writes.

Dry run unless --apply is given.

Usage (from the repo root):
    venv/bin/python utility/location_repair.py --xlsx research/triage/locations/jg_communities_data.xlsx
    PYTHONPATH=. venv/bin/python utility/location_repair.py --local \\
        --original var/jg_communities_data.orig.xlsx --apply
"""

import argparse
import collections
import os
import re
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_SOURCE = os.path.join(REPO_ROOT, "research/triage/locations/jg_communities_data.xlsx")
LOST = "\ufffd"
_NON_ASCII_RUN = re.compile(r"[^\x00-\x7f]+")


def _to_byte(ch):
    """The byte ch stood for when UTF-8 was read as cp1252, or None."""
    try:
        return ch.encode("cp1252")
    except UnicodeEncodeError:
        if 0x80 <= ord(ch) <= 0x9f:   # cp1252 holes 81 8d 8f 90 9d
            return bytes([ord(ch)])
        return None


def _is_mojibake_char(ch):
    b = _to_byte(ch)
    return b is not None and b[0] >= 0x80


def _pieces(run):
    """Split run into maximal pieces that are / are not mojibake-able."""
    pieces = []
    for ch in run:
        kind = _is_mojibake_char(ch)
        if pieces and pieces[-1][0] == kind:
            pieces[-1][1] += ch
        else:
            pieces.append([kind, ch])
    return pieces


def repair_text(text):
    """(repaired text, number of pieces next to lost bytes left undecoded)."""
    out, pos, failed = [], 0, 0
    for m in _NON_ASCII_RUN.finditer(text):
        out.append(text[pos:m.start()])
        pos = m.end()
        run = m.group(0)
        for is_moj, piece in _pieces(run):
            if is_moj:
                try:
                    out.append(b"".join(_to_byte(c) for c in piece).decode("utf-8"))
                    continue
                except UnicodeDecodeError:
                    # Correct text such as a curly apostrophe also lands
                    # here; only a run cut by lost bytes counts as a failure.
                    failed += LOST in run
            out.append(piece)
    out.append(text[pos:])
    return "".join(out), failed


def matches_with_losses(damaged, original):
    """True if damaged equals original except where bytes became U+FFFD."""
    pattern = "".join(".{1,4}" if LOST in seg else re.escape(seg)
                      for seg in re.split(f"({LOST}+)", damaged))
    return re.fullmatch(pattern, original, re.S) is not None


def repair_xlsx(path, apply):
    import openpyxl
    wb = openpyxl.load_workbook(path)
    counts, failed = collections.Counter(), 0
    for ws in wb:
        header = [c.value for c in ws[1]]
        for row in ws.iter_rows(min_row=2):
            for cell in row:
                if not isinstance(cell.value, str):
                    continue
                fixed, n = repair_text(cell.value)
                failed += n
                if fixed != cell.value:
                    counts[header[cell.column - 1]] += 1
                    cell.value = fixed
    print(f"{path}: {sum(counts.values())} cells to repair, {failed} undecodable runs")
    print(f"  per column: {dict(counts)}")
    if apply and counts:
        wb.save(path)
        print("  saved")


def _sheet_by_id(path):
    import openpyxl
    ws = openpyxl.load_workbook(path, read_only=True).active
    rows = ws.iter_rows(values_only=True)
    header = next(rows)
    return {str(r[0]): dict(zip(header, r)) for r in rows}


def plan_records(records, source, original):
    """(updates keyed by location_id, per-column counts, unresolved cells)."""
    updates, counts, unresolved = [], collections.Counter(), []
    for record in records:
        loc_id = str(record["location_id"])
        update = {}
        for field, value in record.items():
            if not isinstance(value, str):
                continue
            fixed, failed = repair_text(value)
            if failed or LOST in fixed:
                good = source.get(loc_id, {}).get(field)
                raw = original.get(loc_id, {}).get(field)
                if not (isinstance(good, str) and isinstance(raw, str)
                        and matches_with_losses(value, raw)):
                    unresolved.append((loc_id, field, value[:80]))
                    continue
                fixed = good
            if fixed != value:
                update[field] = fixed
                counts[field] += 1
        if update:
            update["location_id"] = record["location_id"]
            updates.append(update)
    return updates, counts, unresolved


def repair_base(env, source_path, original_path, apply):
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from add_field import connect
    db = connect(env)
    source, original = _sheet_by_id(source_path), _sheet_by_id(original_path)
    updates, counts, unresolved = plan_records(db.scan_all("Locations"), source, original)
    print(f"{env}: {len(updates)} rows to repair")
    print(f"  per column: {dict(counts)}")
    if unresolved:
        print(f"  unresolved, nothing written: {unresolved}")
        return 1
    if apply and updates:
        db.update("Locations", updates)
        left = plan_records(db.scan_all("Locations"), source, original)[0]
        print(f"  applied {len(updates)}; rows still needing repair: {len(left)}")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Repair Locations mojibake.")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--xlsx", help="spreadsheet to repair in place")
    target.add_argument("--local", dest="env", action="store_const", const="LOCAL")
    target.add_argument("--stage", dest="env", action="store_const", const="CLOUD_STAGE")
    target.add_argument("--prod", dest="env", action="store_const", const="CLOUD_PROD")
    parser.add_argument("--source", default=DEFAULT_SOURCE,
                        help="repaired spreadsheet, for cells that lost bytes")
    parser.add_argument("--original", help="original spreadsheet (before repair)")
    parser.add_argument("--apply", action="store_true", help="write (default: dry run)")
    args = parser.parse_args(argv)
    if args.xlsx:
        repair_xlsx(args.xlsx, args.apply)
        return 0
    if not args.original:
        parser.error("--original is required for a NocoDB base")
    return repair_base(args.env, args.source, args.original, args.apply)


if __name__ == "__main__":
    sys.exit(main())
