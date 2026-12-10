import os
import tempfile
import unittest

import birddog.wiki as wiki
from birddog.store import SQLiteKeyValueStore
from birddog.wiki import register_archive_root, archive_root_label, ROOT_HUB_TITLE

from utility import rename_archive as ra

_BASE = "https://uk.wikisource.org/wiki/"
_ROOT = "Архів:ІР_НБУВ"
_OTHER = "Архів:ДАКО"


class FakeDB:
    """Just enough of the NocoDB backend for rename_archive: scan() with eq /
    startswith filters, and update() keyed by url."""

    def __init__(self, tables):
        self.tables = {name: [dict(r) for r in recs] for name, recs in tables.items()}
        self.updates = []

    def scan(self, table, where=None, fields=None, limit=100, cursor=None):
        field, op, value = where
        if op == "eq":
            recs = [r for r in self.tables[table] if r.get(field) == value]
        elif op == "startswith":
            recs = [r for r in self.tables[table] if (r.get(field) or "").startswith(value)]
        else:
            raise AssertionError(f"unexpected op {op!r}")
        start = cursor or 0
        page = recs[start:start + limit]
        nxt = start + limit if start + limit < len(recs) else None
        return [dict(r) for r in page], nxt

    def update(self, table, records):
        self.updates.append((table, records))
        by_url = {r["url"]: r for r in self.tables[table]}
        for rec in records:
            by_url[rec["url"]].update(rec)


def page(title, label):
    return {"url": _BASE + title, "label": label, "root_label": label.split("/")[0],
            "seq_label": wiki.sequential_page_label(label)}


def doc(n, label):
    return {"url": f"https://commons.wikimedia.org/wiki/File:Doc_{n}.pdf", "label": label,
            "root_label": label.split("/")[0], "seq_label": wiki.sequential_page_label(label)}


class TestRenameArchive(unittest.TestCase):
    def setUp(self):
        self._orig_kv, self._orig_cache = wiki._archive_roots_kv, wiki._archive_roots_cache
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        self._tmp = tmp.name
        wiki._archive_roots_kv = SQLiteKeyValueStore(db_path=self._tmp)
        wiki._archive_roots_cache = {}
        register_archive_root(_ROOT, label="IR-NBUV")
        register_archive_root(_OTHER, label="DAKO")

    def tearDown(self):
        wiki._archive_roots_kv, wiki._archive_roots_cache = self._orig_kv, self._orig_cache
        os.remove(self._tmp)

    def make_db(self, pages=None, docs=None):
        return FakeDB({
            "Pages": pages if pages is not None else [
                # stored with the old curated label "IR"
                page(_ROOT, "IR"),
                page(_ROOT + "/123", "IR/123"),
                page(_ROOT + "/123/4", "IR/123/4"),
                page(_OTHER + "/1", "DAKO/1"),
                # a sibling title sharing the url prefix must not match
                page("Архів:ІР_НБУВ_Інше/1", "Other/1"),
            ],
            "Documents": docs if docs is not None else [
                doc(1, "IR/123/4"), doc(2, "DAKO/1"),
            ],
        })

    def run_rename(self, db, archive, new):
        title, label = ra.resolve_archive(wiki, archive)
        p = ra.plan(db, wiki, title, label, new)
        ra.apply(db, wiki, title, new, p)
        return p

    def test_relabels_pages_docs_and_list(self):
        db = self.make_db()
        p = self.run_rename(db, "IR-NBUV", "IR-X")

        self.assertEqual(p["old_labels"], ["IR", "IR-NBUV"])
        pages = {r["url"]: r for r in db.tables["Pages"]}
        self.assertEqual(pages[_BASE + _ROOT]["label"], "IR-X")
        self.assertEqual(pages[_BASE + _ROOT + "/123/4"]["label"], "IR-X/123/4")
        self.assertEqual(pages[_BASE + _ROOT + "/123/4"]["root_label"], "IR-X")
        self.assertEqual(pages[_BASE + _ROOT + "/123/4"]["seq_label"],
                         wiki.sequential_page_label("IR-X/123/4"))
        self.assertEqual(pages[_BASE + _OTHER + "/1"]["label"], "DAKO/1")
        self.assertEqual(pages[_BASE + "Архів:ІР_НБУВ_Інше/1"]["label"], "Other/1")
        docs = {r["label"] for r in db.tables["Documents"]}
        self.assertEqual(docs, {"IR-X/123/4", "DAKO/1"})
        self.assertEqual(archive_root_label(_ROOT), "IR-X")

    def test_same_label_only_relabels_the_database(self):
        # the list already says IR-NBUV; the rows still carry the curated "IR"
        db = self.make_db()
        p = self.run_rename(db, _ROOT, "IR-NBUV")

        self.assertFalse(p["kv_change"])
        self.assertEqual({r["label"] for r in db.tables["Documents"]}, {"IR-NBUV/123/4", "DAKO/1"})

    def test_second_run_has_nothing_to_do(self):
        db = self.make_db()
        self.run_rename(db, "IR-NBUV", "IR-X")
        title, label = ra.resolve_archive(wiki, "IR-X")
        p = ra.plan(db, wiki, title, label, "IR-X")
        self.assertEqual((p["page_updates"], p["doc_updates"], p["kv_change"]), ([], [], False))

    def test_refuses_a_label_used_by_another_archive(self):
        with self.assertRaisesRegex(ValueError, "already used"):
            self.run_rename(self.make_db(), "IR-NBUV", "DAKO")

    def test_refuses_a_label_stored_on_another_archives_pages(self):
        # e.g. NIAB-2 -> NIAB while НГАБ's pages still say NIAB
        db = self.make_db(pages=[page(_ROOT, "IR"), page(_OTHER + "/1", "Taken/1")])
        with self.assertRaisesRegex(ValueError, "rename that archive first"):
            self.run_rename(db, "IR-NBUV", "Taken")

    def test_refuses_an_old_label_shared_with_another_archive(self):
        db = self.make_db(pages=[page(_ROOT, "Shared"), page(_OTHER + "/1", "Shared/1")])
        with self.assertRaisesRegex(ValueError, "can't tell their documents apart"):
            self.run_rename(db, "IR-NBUV", "IR-X")

    def test_rejects_spaces_and_slashes(self):
        for bad in ("Wiki Kyiv", "A/B", ""):
            with self.assertRaises(ValueError):
                ra.check_label(bad)

    def test_hub_needs_the_constant_first(self):
        with self.assertRaisesRegex(ValueError, "ROOT_HUB_LABEL"):
            self.run_rename(self.make_db(), ROOT_HUB_TITLE, "Something-Else")

    def test_hub_relabels_rows_to_the_constant(self):
        db = self.make_db(pages=[page(ROOT_HUB_TITLE, "HOME")], docs=[])
        p = self.run_rename(db, "HOME", wiki.ROOT_HUB_LABEL)
        self.assertFalse(p["kv_change"])
        self.assertEqual(db.tables["Pages"][0]["label"], wiki.ROOT_HUB_LABEL)

    def test_unknown_archive(self):
        with self.assertRaises(ValueError):
            ra.resolve_archive(wiki, "No-Such-Label")
        with self.assertRaises(ValueError):
            ra.resolve_archive(wiki, _ROOT + "/123")


if __name__ == "__main__":
    unittest.main()
