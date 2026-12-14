#!/usr/bin/env python3
"""
Apply the FTP-link Documents policy retroactively, to Documents that were
linked to an FTP file before birddog started applying it at link time.

The rules are the ones birddog/ftp.py applies to a new link (policy, user
2026-12-10), and this script calls the same function for them:

  1. a "save" with a blank save_status becomes "complete" - the file is on
     the repo, so that save is done rather than merely claimed by an import
  2. any other process code is flagged as an anomaly, with the code in the
     comment; the code itself is never rewritten
  3. a save_status the link contradicts - pending, error or collision - is
     flagged as an anomaly as well, and left as it stands ("scheduled" is
     left alone: the uploader may be mid-transfer and settles it itself)
  4. a file name matching none of the linked FTP file names, minus suffix,
     is flagged as an anomaly too

Only the fields that actually change are written, so a second run over the
same records writes nothing. Documents with no FTP link are not touched.

Dry run unless --apply is given.

Usage (from the repo root):
    venv/bin/python utility/ftp_link_policy.py --local
    venv/bin/python utility/ftp_link_policy.py --local --apply
    venv/bin/python utility/ftp_link_policy.py --stage --limit 50
    venv/bin/python utility/ftp_link_policy.py --prod --apply
"""

import argparse
import collections
import logging
import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, os.path.join(REPO_ROOT, "utility"))

from birddog.ftp import (            # noqa: E402  (after the path setup)
    _DOC_TABLE, _FTP_TABLE, _POLICY_DOC_FIELDS, link_policy_fields,
)

_LINK_FIELD = "ftp_items"            # Documents -> FTP Site (m:m)
_LINKED = ("num_ftp_items", "gt", 0) # rollup: at least one FTP file
_SCAN_FIELDS = _POLICY_DOC_FIELDS + [_LINK_FIELD]
_WRITE_BATCH = 100
_SAMPLES = 10


def _ftp_names(db, docs):
    """{document Id: [file name, ...]} for one page of Documents."""
    ids = sorted({i for doc in docs for i in (doc.get(_LINK_FIELD) or [])})
    rows = db.read(_FTP_TABLE, ids, fields=["Id", "filename", "path"]) if ids else []
    by_id = {}
    for row in rows:
        if not row:                  # dangling link: the FTP row is gone
            continue
        name = row.get("filename") or os.path.basename(row.get("path") or "")
        if name:
            by_id[row["Id"]] = name
    return {
        doc["Id"]: [by_id[i] for i in (doc.get(_LINK_FIELD) or []) if i in by_id]
        for doc in docs
    }


def plan(db, limit=None, page=100):
    """
    ([{url, ...fields} to write], documents seen, per-field change counts).
    """
    updates, counts, seen, cursor = [], collections.Counter(), 0, None
    while True:
        docs, cursor = db.scan(_DOC_TABLE, where=_LINKED, fields=_SCAN_FIELDS,
                               limit=page, cursor=cursor, use_v3=True)
        if not docs:
            break
        names = _ftp_names(db, docs)
        for doc in docs:
            seen += 1
            fields = link_policy_fields(doc, names.get(doc["Id"], []))
            if fields:
                counts.update(fields.keys())
                updates.append({"url": doc["url"], **fields})
            if limit and seen >= limit:
                return updates, seen, counts
        print(f"  ... {seen} document(s) examined, {len(updates)} to change",
              file=sys.stderr)
        if not cursor:
            break
    return updates, seen, counts


def describe(updates, seen, counts):
    print(f"{seen} document(s) linked to an FTP file; "
          f"{len(updates)} need a change")
    for field, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        print(f"  {field}: {n}")
    for update in updates[:_SAMPLES]:
        changed = ", ".join(f"{k}={v!r}" for k, v in update.items() if k != "url")
        print(f"  e.g. {update['url']}\n        {changed}")
    if len(updates) > _SAMPLES:
        print(f"  ... and {len(updates) - _SAMPLES} more")


def apply_updates(db, updates):
    written = 0
    for i in range(0, len(updates), _WRITE_BATCH):
        batch = updates[i:i + _WRITE_BATCH]
        db.update(_DOC_TABLE, batch)
        written += len(batch)
        print(f"  written {written}/{len(updates)}", file=sys.stderr)
    return written


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Apply the FTP-link Documents policy to already-linked records.")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--local", dest="env", action="store_const", const="LOCAL")
    target.add_argument("--stage", dest="env", action="store_const", const="CLOUD_STAGE")
    target.add_argument("--prod", dest="env", action="store_const", const="CLOUD_PROD")
    parser.add_argument("--apply", action="store_true",
                        help="write the changes (default: dry run)")
    parser.add_argument("--limit", type=int,
                        help="stop after this many documents (trial run)")
    parser.add_argument("--page", type=int, default=100, help="scan page size")
    args = parser.parse_args(argv)

    from add_field import connect
    db = connect(args.env)
    logging.getLogger().setLevel(logging.WARNING)

    print(f"{args.env}: {'applying' if args.apply else 'dry run of'} the FTP-link "
          f"document policy")
    updates, seen, counts = plan(db, args.limit, args.page)
    describe(updates, seen, counts)
    if not args.apply:
        print("dry run: nothing written (use --apply)")
        return 0
    if not updates:
        return 0
    written = apply_updates(db, updates)
    left = plan(db, args.limit, args.page)[0]
    print(f"applied {written}; documents still needing a change: {len(left)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
