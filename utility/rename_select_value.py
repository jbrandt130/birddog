#!/usr/bin/env python3
"""
Rename one value of a single or multi select field: the column option, every
record holding it, and its Schema Values row.

For OLD:NEW this
  1. adds NEW to the column's options (OLD's color is kept),
  2. rewrites every record holding OLD to hold NEW instead (other values of a
     multi select stay as they are),
  3. removes OLD from the column's options, once no record holds it,
  4. renames the Schema Values row (field_value, and OLD in its description).

Each step is skipped if it is already done, so an interrupted run can simply
be run again. Stop the app first: a running app holds the old schema.

Usage (from anywhere; exactly one target is required):
    venv/bin/python utility/rename_select_value.py --local Documents language Ukranian:Ukrainian
"""

import argparse
import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

from utility.add_field import add_target_args, column_options, connect, get_column

SELECT_UIDTS = {"SingleSelect", "MultiSelect"}
BATCH_SIZE = 100

def parse_pair(text):
    old, sep, new = text.partition(":")
    if not sep or not old or not new or old == new or any(c in new for c in ",/"):
        raise argparse.ArgumentTypeError(f"expected OLD:NEW (NEW without ',' or '/'), got {text!r}")
    return old, new

def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Rename a select value and its Schema Values row.")
    parser.add_argument("table")
    parser.add_argument("field")
    parser.add_argument("rename", type=parse_pair, metavar="OLD:NEW")
    add_target_args(parser)
    parser.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    return parser.parse_args(argv)

def as_list(value):
    """Select values as read: a list, or NocoDB's comma-joined string."""
    if not value:
        return []
    if isinstance(value, str):
        return [v for v in value.split(",") if v]
    return list(value)

def renamed(values, old, new):
    out = []
    for v in values:
        v = new if v == old else v
        if v not in out:      # a record holding both keeps NEW once
            out.append(v)
    return out

def records_with(db, table, field, old):
    found, cursor = [], None
    while True:
        records, cursor = db.scan(table, limit=1000, cursor=cursor, fields=["Id", field])
        found.extend(r for r in records if old in as_list(r.get(field)))
        if not cursor:
            return found

def schema_value_rows(db, table, field, value):
    return [r for r in db.scan_all("Schema Values")
            if r.get("table_name") == table and r.get("field_name") == field
            and r.get("field_value") == value]

def plan(db, table, field, old, new):
    column = get_column(db, table, field)
    if column is None:
        raise ValueError(f"no field {table}.{field}")
    if column["uidt"] not in SELECT_UIDTS:
        raise ValueError(f"{table}.{field} is {column['uidt']}, not a select")
    options = column_options(column)
    steps = []
    if new not in options:
        steps.append(("add option", None))
    records = records_with(db, table, field, old)
    if records:
        steps.append(("rewrite records", records))
    if old in options:
        steps.append(("remove option", None))
    old_rows = schema_value_rows(db, table, field, old)
    if old_rows and schema_value_rows(db, table, field, new):
        raise ValueError(f"Schema Values has rows for both {old!r} and {new!r}; fix by hand")
    if old_rows:
        steps.append(("rename Schema Values row", old_rows))
    return steps

def describe(table, field, old, new, step):
    kind, data = step
    where = f"{table}.{field}"
    if kind == "add option":
        return f"add option {new!r} to {where}"
    if kind == "rewrite records":
        ids = [r["Id"] for r in data]
        shown = ids if len(ids) <= 30 else ids[:30] + ["..."]
        return f"rewrite {old!r} -> {new!r} in {len(ids)} {table} record(s): {shown}"
    if kind == "remove option":
        return f"remove option {old!r} from {where}"
    return (f"rename Schema Values row(s) {[r['Id'] for r in data]} for {where}: "
            f"{old!r} -> {new!r} (field_value and description)")

def column_url(db, table, field):
    return f"{db._host}/api/v2/meta/columns/{get_column(db, table, field)['id']}"

def apply(db, table, field, old, new, step):
    kind, data = step
    if kind == "add option":
        url = column_url(db, table, field)
        full = db._fetch(url)
        options = full["colOptions"]["options"]
        if new not in [o["title"] for o in options]:
            old_opt = next((o for o in options if o["title"] == old), None)
            start = max((o.get("order") or 0 for o in options), default=0)
            option = {"title": new, "order": start + 1}
            if old_opt and old_opt.get("color"):
                option["color"] = old_opt["color"]
            options.append(option)
            db._fetch(url, json=full, method="PATCH")
    elif kind == "rewrite records":
        url = db._records_url(db._table_id(table))
        updates = [{"Id": r["Id"], field: ",".join(renamed(as_list(r.get(field)), old, new))}
                   for r in data]
        for i in range(0, len(updates), BATCH_SIZE):
            db._fetch(url, json=updates[i:i + BATCH_SIZE], method="PATCH")
    elif kind == "remove option":
        left = records_with(db, table, field, old)
        if left:
            raise RuntimeError(f"{len(left)} record(s) still hold {old!r}; run again")
        url = column_url(db, table, field)
        full = db._fetch(url)
        full["colOptions"]["options"] = [o for o in full["colOptions"]["options"] if o["title"] != old]
        db._fetch(url, json=full, method="PATCH")
    else:
        db._fetch(db._records_url(db._table_id("Schema Values")), method="PATCH", json=[
            {"Id": r["Id"], "field_value": new,
             "description": (r.get("description") or "").replace(old, new) or None}
            for r in data
        ])

def verify(db, table, field, old, new):
    options = column_options(get_column(db, table, field))
    problems = []
    if new not in options:
        problems.append(f"option {new!r} missing")
    if old in options:
        problems.append(f"option {old!r} still present")
    left = records_with(db, table, field, old)
    if left:
        problems.append(f"{len(left)} record(s) still hold {old!r}")
    if schema_value_rows(db, table, field, old) or not schema_value_rows(db, table, field, new):
        problems.append("Schema Values row not renamed")
    if problems:
        raise RuntimeError("check failed: " + "; ".join(problems))

def main(argv=None):
    args = parse_args(argv)
    (old, new), table, field = args.rename, args.table, args.field
    from birddog.abstract_database import ConfigError, FailedIO, InvalidTableName
    try:
        db = connect(args.env)
        print(f"Target: {args.env}")
        try:
            steps = plan(db, table, field, old, new)
        except InvalidTableName:
            print(f"No table named {table!r}.", file=sys.stderr)
            return 1
        except ValueError as err:
            print(f"Error: {err}", file=sys.stderr)
            return 1
        if not steps:
            print("Nothing to do: already renamed.")
            return 0
        for step in steps:
            print("  " + describe(table, field, old, new, step))
        if not args.yes:
            try:
                answer = input(f"Type {args.env} to apply these changes: ").strip()
            except EOFError:
                answer = ""
            if answer != args.env:
                print("Aborted. Nothing was changed.")
                return 1
        for step in steps:
            apply(db, table, field, old, new, step)
            print("  done: " + describe(table, field, old, new, step))
        verify(db, table, field, old, new)
    except ConfigError as err:
        print(f"Configuration error: {err}", file=sys.stderr)
        return 1
    except (FailedIO, RuntimeError) as err:
        print(f"\nFailed: {err}\nSome changes may already be applied. "
              "Run again to continue.", file=sys.stderr)
        return 1
    print("Done.")
    return 0

if __name__ == "__main__":
    sys.exit(main())
