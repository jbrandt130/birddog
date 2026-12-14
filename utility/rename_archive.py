#!/usr/bin/env python3
"""
Rename an archive's label: its entry in the archive list (KV store) and the
label fields of every Pages and Documents row that carries it.

For ARCHIVE NEW this
  1. rewrites label, root_label and seq_label on the Documents whose
     root_label is one of the archive's old labels (the lookups copied them
     from an owning page),
  2. rewrites label, root_label and seq_label on the archive's own Pages: the
     root page and every page under it, found by url (so rows whose label is
     stale or came from the curated table are caught too), plus the importer's
     "Document without a page" rows, whose url is the document itself and
     which only their root_label ties to the archive,
  3. sets the label in the archive list.

Only the first label segment changes ("IR/123/4" -> "IR-NBUV/123/4"); the rest
of each label is kept as written, since the importer can label pages
differently from the scraper. Filenames are left alone: a filename may have
been set by hand, and files may already be saved under it.

ARCHIVE is the archive's wiki title (e.g. "Архів:ІР_НБУВ") or its current label
in the archive list. NEW may equal the current label: then only the database
rows are brought in line with it (e.g. a curated archive whose list label
already differs from the label its pages were stored with).

The hub page (Архів:Архіви) has no list entry: its label is ROOT_HUB_LABEL in
birddog/wiki.py and static/js/birddog.js. Deploy that change first; then this
relabels its database rows.

Each step is skipped if it is already done, so an interrupted run can simply be
run again. Pause birddog first (/bad_dog), so the updater doesn't write old
labels while this runs, and redeploy afterwards: the running service keeps the
archive list in memory and only re-reads it on restart.

Usage (from anywhere; exactly one target is required):
    venv/bin/python utility/rename_archive.py --prod TSDAZU TSDAHOU
    venv/bin/python utility/rename_archive.py --local "Архів:НІАБ" NIAB
"""

import argparse
import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

from utility.add_field import add_target_args, connect

PAGE_SIZE = 100
UPDATE_BATCH = 100
LABEL_FIELDS = ["label", "root_label", "seq_label"]


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Rename an archive label in the archive list and the database.")
    add_target_args(parser)
    parser.add_argument("archive", help="the archive's wiki title, or its current label in the archive list")
    parser.add_argument("new_label", help="the new label (no spaces or '/')")
    parser.add_argument("--yes", action="store_true", help="apply without asking")
    return parser.parse_args(argv)


def check_label(label):
    if not label or label != label.strip() or any(c in label for c in " /,~"):
        raise ValueError(f"label {label!r} must be non-empty, with no spaces, '/', ',' or '~'")


def use_target_kv(env_name):
    """Point the archive list at the target's KV store. LOCAL is the SQLite
    store in the repo (connect() has already chdir'd there); STAGE and PROD are
    DynamoDB tables, picked by BIRDDOG_NOCODB_ENV (set by connect())."""
    import birddog.wiki as wiki
    if env_name != "LOCAL":
        from birddog.store import DynamoDBKeyValueStore
        wiki._archive_roots_kv = DynamoDBKeyValueStore()
    wiki._archive_roots_cache = None
    return wiki


def resolve_archive(wiki, archive):
    """(title, current list label or None for the hub)."""
    if archive in (wiki.ROOT_HUB_LABEL, "HOME") or ":" in archive or archive.startswith(wiki.WIKI_NAMESPACE):
        title = wiki.ROOT_HUB_TITLE if archive in (wiki.ROOT_HUB_LABEL, "HOME") else wiki.canonicalize_title(archive)
        if title == wiki.ROOT_HUB_TITLE:
            return title, None
        if not wiki.is_root_title(title):
            raise ValueError(f"{title!r} is not an archive root title")
        label = wiki.archive_root_label(title)
        if label is None:
            raise ValueError(f"{title!r} is not in the archive list")
        return title, label
    matches = [e for e in wiki.all_archive_roots() if e["label"] == archive]
    if not matches:
        raise ValueError(f"no archive in the list has the label {archive!r}")
    if len(matches) > 1:
        raise ValueError(f"label {archive!r} is shared by {[e['title'] for e in matches]}; give the title instead")
    return matches[0]["title"], matches[0]["label"]


def scan_all(db, table, where, fields):
    cursor = None
    while True:
        recs, cursor = db.scan(table, where=where, fields=fields, limit=PAGE_SIZE, cursor=cursor)
        yield from recs
        if not cursor:
            break


def relabel(rec, new_label):
    """The label fields of rec with the first segment set to new_label, or None
    when they already are."""
    from birddog.wiki import sequential_page_label
    label = rec.get("label") or ""
    tail = label.split("/", 1)[1] if "/" in label else ""
    new = "/".join(p for p in (new_label, tail) if p)
    fields = {"label": new, "root_label": new_label, "seq_label": sequential_page_label(new)}
    if all(rec.get(k) == v for k, v in fields.items()):
        return None
    return fields


def archive_pages(db, root_url, root_title, labels):
    """The archive's Pages: its wiki pages by url, and pages carrying one of
    labels whose url isn't another archive's wiki page (importer rows whose
    url is the document). Returns (pages, root_labels seen on its wiki pages)."""
    from birddog.wiki import archive_root_title_from_url
    fields = ["url"] + LABEL_FIELDS
    by_url = {}
    for where in (("url", "eq", root_url), ("url", "startswith", root_url + "/")):
        for r in scan_all(db, "Pages", where, fields):
            by_url[r["url"]] = r
    seen = {r.get("root_label") for r in by_url.values() if r.get("root_label")}
    for label in sorted(set(labels) | seen):
        for r in scan_all(db, "Pages", ("root_label", "eq", label), fields):
            if archive_root_title_from_url(r["url"]) in (None, root_title):
                by_url.setdefault(r["url"], r)
    return list(by_url.values()), seen


def pages_elsewhere(db, label, root_title):
    """Urls of Pages of another known archive (by url) whose root_label is
    label. A page whose url isn't a known archive's wiki page belongs to
    whichever archive has its root_label, so it never counts here."""
    from birddog.wiki import archive_root_title_from_url
    result = []
    for r in scan_all(db, "Pages", ("root_label", "eq", label), ["url", "root_label"]):
        other = archive_root_title_from_url(r["url"])
        if other is not None and other != root_title:
            result.append(r["url"])
    return result


def plan(db, wiki, title, list_label, new_label):
    from birddog.database_updater import normalize_url
    check_label(new_label)
    if title == wiki.ROOT_HUB_TITLE and new_label != wiki.ROOT_HUB_LABEL:
        raise ValueError(f"the hub's label is the ROOT_HUB_LABEL constant ({wiki.ROOT_HUB_LABEL!r}); "
                         f"change and deploy it first, then run this with {wiki.ROOT_HUB_LABEL!r}")
    others = [e["title"] for e in wiki.all_archive_roots() if e["label"] == new_label and e["title"] != title]
    if others:
        raise ValueError(f"label {new_label!r} is already used by {others} in the archive list")
    clash = pages_elsewhere(db, new_label, title)
    if clash:
        raise ValueError(f"label {new_label!r} is already the root_label of {len(clash)} page(s) of another "
                         f"archive, e.g. {clash[0]}; rename that archive first")

    root_url = normalize_url(wiki.page_url_from_title(title))
    # labels the archive's rows may carry: its list label, its curated label,
    # and whatever its wiki pages say
    known = {l for l in (list_label, wiki.LABELS_BY_PREFIX.get(title)) if l}
    if title == wiki.ROOT_HUB_TITLE:
        known.add("HOME")
    known.discard(new_label)
    pages, seen = archive_pages(db, root_url, title, known)
    old_labels = (known | seen) - {new_label}
    for old in sorted(old_labels):
        # Documents are found by root_label alone, so an old label must belong
        # to this archive only
        clash = pages_elsewhere(db, old, title)
        if clash:
            raise ValueError(f"old label {old!r} is also the root_label of {len(clash)} page(s) of another "
                             f"archive, e.g. {clash[0]}; can't tell their documents apart")

    page_updates = [dict(url=r["url"], **f) for r in pages if (f := relabel(r, new_label))]
    doc_updates = []
    for old in sorted(old_labels):
        for r in scan_all(db, "Documents", ("root_label", "eq", old), ["url"] + LABEL_FIELDS):
            fields = relabel(r, new_label)
            if fields:
                doc_updates.append(dict(url=r["url"], **fields))
    kv_change = list_label is not None and list_label != new_label
    return {"old_labels": sorted(old_labels), "pages": len(pages),
            "page_updates": page_updates, "doc_updates": doc_updates, "kv_change": kv_change}


def describe(title, list_label, new_label, p):
    lines = [f"Archive: {title}",
             f"  label in the archive list: {list_label if list_label is not None else '(hub constant)'}",
             f"  old labels in the database: {', '.join(p['old_labels']) or '(none)'}",
             f"  new label: {new_label}",
             f"  Documents to relabel: {len(p['doc_updates'])}",
             f"  Pages to relabel: {len(p['page_updates'])} of {p['pages']}",
             f"  archive list: {'set label to ' + new_label if p['kv_change'] else 'already ' + new_label if list_label else 'no entry'}"]
    for u in (p["doc_updates"] + p["page_updates"])[:3]:
        lines.append(f"    e.g. {u['url']}: {u['label']}")
    return "\n".join(lines)


def update_in_batches(db, table, updates):
    for i in range(0, len(updates), UPDATE_BATCH):
        db.update(table, updates[i:i + UPDATE_BATCH])
        print(f"  {table}: {min(i + UPDATE_BATCH, len(updates))}/{len(updates)}")


def apply(db, wiki, title, new_label, p):
    update_in_batches(db, "Documents", p["doc_updates"])
    update_in_batches(db, "Pages", p["page_updates"])
    if p["kv_change"]:
        wiki.update_archive_root(title, label=new_label)
        print(f"  archive list: {title} -> {new_label}")


def main(argv=None):
    args = parse_args(argv)
    from birddog.abstract_database import ConfigError, FailedIO
    try:
        db = connect(args.env)
        wiki = use_target_kv(args.env)
        print(f"Target: {args.env}")
        try:
            title, list_label = resolve_archive(wiki, args.archive)
            p = plan(db, wiki, title, list_label, args.new_label)
        except ValueError as err:
            print(f"Error: {err}", file=sys.stderr)
            return 1
        print(describe(title, list_label, args.new_label, p))
        if not (p["doc_updates"] or p["page_updates"] or p["kv_change"]):
            print("Nothing to do: already renamed.")
            return 0
        if not args.yes:
            try:
                answer = input(f"Type {args.env} to apply these changes: ").strip()
            except EOFError:
                answer = ""
            if answer != args.env:
                print("Aborted. Nothing was changed.")
                return 1
        apply(db, wiki, title, args.new_label, p)
    except ConfigError as err:
        print(f"Configuration error: {err}", file=sys.stderr)
        return 1
    except (FailedIO, RuntimeError) as err:
        print(f"\nFailed: {err}\nSome changes may already be applied. "
              "Run again to continue.", file=sys.stderr)
        return 1
    print("Done. Redeploy birddog so the service re-reads the archive list.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
