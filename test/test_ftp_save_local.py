"""
Integration tests for birddog.ftp_save against the LOCAL NocoDB.

Real: the local NocoDB (Documents, FTP Site) and Wikimedia Commons (file info
and downloads, so this needs the network). Fake: the SFTP server, so nothing
is ever sent to JewishGen.

The tests borrow real Documents rows (found by url), set them to the state a
test needs, and put every field they touched back afterwards. FTP Site rows
they create are deleted. Other "scheduled" Documents are left alone: the
manager only ever sees the rows a test borrowed.

Run (from the project root, NocoDB running in Docker):
    BIRDDOG_NOCODB_ENV=LOCAL NOCODB_API_TOKEN_LOCAL=... \
        .venv/bin/python -m unittest test.test_ftp_save_local -v

Skipped unless BIRDDOG_NOCODB_ENV=LOCAL and NOCODB_API_TOKEN_LOCAL are set.
"""

import os
import tempfile
import unittest
from unittest.mock import patch

_ENABLED = (os.environ.get("BIRDDOG_NOCODB_ENV") == "LOCAL"
            and bool(os.environ.get("NOCODB_API_TOKEN_LOCAL")))

if _ENABLED:
    from birddog.database import Database
    from birddog import ftp_save
    from birddog.ftp_save import (
        FTPSaveManager, target_path,
        STATUS_PENDING, STATUS_SCHEDULED, STATUS_ERROR, STATUS_COLLISION, STATUS_COMPLETE,
    )
    from test.test_ftp_save import FakeSFTP

_FTP_TABLE = "FTP Site"
_FIELDS = ["Id", "url", "label", "root_label", "filename", "process_code", "save_status"]

# Real rows from the imported spreadsheets, picked by what the test needs.
_SAVE_DOC_LABEL = "DAHMO/K/ELAU_site"       # Commons PDFs with process_code "save"
_NON_WIKI_PREFIX = "https://www.szukajwarchiwach.gov.pl/"


class _OnlyThese:
    """The real Database, except scan() only returns the borrowed rows, so the
    manager never touches anyone else's scheduled Documents."""
    def __init__(self, db, urls):
        self._db = db
        self._urls = set(urls)

    def scan(self, table, *args, **kwargs):
        kwargs["limit"] = 1000
        rows, cursor = self._db.scan(table, *args, **kwargs)
        if table == "Documents":
            rows = [r for r in rows if r.get("url") in self._urls]
        return rows, None

    def __getattr__(self, name):
        return getattr(self._db, name)


@unittest.skipUnless(_ENABLED, "needs BIRDDOG_NOCODB_ENV=LOCAL and NOCODB_API_TOKEN_LOCAL")
class LocalNocoDBSaveTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.db = Database()
        docs = cls.db.scan_all("Documents", fields=_FIELDS)
        cls.save_docs = [d for d in docs
                         if d.get("label") == _SAVE_DOC_LABEL
                         and d.get("process_code") == "save"
                         and (d.get("filename") or "").isascii()
                         and (d.get("url") or "").lower().endswith(".pdf")]
        cls.non_wiki_docs = [d for d in docs
                             if (d.get("url") or "").startswith(_NON_WIKI_PREFIX)
                             and d.get("root_label")]
        if len(cls.save_docs) < 4 or not cls.non_wiki_docs:
            raise unittest.SkipTest(
                "local Documents don't have the expected DAHMO/ANK rows; import the spreadsheets first")

    def setUp(self):
        self._saved = {}       # url -> original {field: value}
        self._paths = []       # FTP Site paths to delete afterwards

    def tearDown(self):
        for path in self._paths:
            row_id = self.db.lookup(_FTP_TABLE, path)
            if row_id:
                self.db.delete(_FTP_TABLE, row_id)
        if self._saved:
            self.db.update("Documents", [{"url": u, **f} for u, f in self._saved.items()])

    # -- helpers ----------------------------------------------------------

    def borrow(self, doc, **fields):
        """Set fields on a real Document, remembering the old values."""
        self._saved.setdefault(doc["url"], {k: doc.get(k) for k in fields})
        self.db.update("Documents", [{"url": doc["url"], **fields}])

    def status(self, doc):
        rows, _ = self.db.scan("Documents", where=("url", "eq", doc["url"]),
                               fields=["save_status"], limit=1)
        return rows[0].get("save_status") if rows else None

    def run_manager(self, docs, sftp, dry_run=False):
        with tempfile.TemporaryDirectory() as scratch, \
             patch.object(ftp_save, "_load_ftp_config",
                          return_value={"host": "fake-sftp", "user": "test", "port": 22,
                                        "heartbeat_interval": 600, "scratch_dir": scratch}), \
             patch.object(FTPSaveManager, "_ensure_connection", return_value=sftp), \
             patch.object(FTPSaveManager, "_close_connection", return_value=None):
            mgr = FTPSaveManager(_OnlyThese(self.db, [d["url"] for d in docs]),
                                 dry_run=dry_run, batch=50, pause=0, root="/")
            return mgr.run_batch()

    # -- tests ------------------------------------------------------------

    def test_scan_finds_a_scheduled_document(self):
        doc = self.save_docs[0]
        self.borrow(doc, save_status=STATUS_SCHEDULED)
        rows = self.db.scan_all("Documents", where=("save_status", "eq", STATUS_SCHEDULED),
                                fields=["url"])
        self.assertIn(doc["url"], {r["url"] for r in rows})

    def test_saves_real_commons_pdf_and_links_it(self):
        doc = self.save_docs[0]
        path = target_path(doc)
        self._paths.append(path)
        self.borrow(doc, save_status=STATUS_SCHEDULED)
        sftp = FakeSFTP()

        counts = self.run_manager([doc], sftp)

        self.assertEqual(counts[STATUS_COMPLETE], 1, counts)
        self.assertEqual(self.status(doc), STATUS_COMPLETE)
        self.assertIn(path, sftp.files)
        self.assertTrue(sftp.files[path].startswith(b"%PDF"), "uploaded file isn't a PDF")
        row_id = self.db.lookup(_FTP_TABLE, path)
        self.assertTrue(row_id, "no FTP Site row written")
        self.assertIn(doc["Id"], self.db.get_links(_FTP_TABLE, "source_docs", row_id))

        # scheduled again with the same file already on the server -> complete, no upload
        self.borrow(doc, save_status=STATUS_SCHEDULED)
        sftp.puts.clear()
        counts = self.run_manager([doc], sftp)
        self.assertEqual(counts[STATUS_COMPLETE], 1, counts)
        self.assertEqual(sftp.puts, [])

    def test_different_file_at_target_is_collision(self):
        doc = self.save_docs[1]
        path = target_path(doc)
        self.borrow(doc, save_status=STATUS_SCHEDULED)
        sftp = FakeSFTP(files={path: b"%PDF-1.4 a different file"})

        counts = self.run_manager([doc], sftp)

        self.assertEqual(counts[STATUS_COLLISION], 1, counts)
        self.assertEqual(self.status(doc), STATUS_COLLISION)
        self.assertEqual(sftp.files[path], b"%PDF-1.4 a different file")

    def test_non_wiki_url_is_error(self):
        doc = self.non_wiki_docs[0]
        self.borrow(doc, save_status=STATUS_SCHEDULED)

        counts = self.run_manager([doc], FakeSFTP())

        self.assertEqual(counts[STATUS_ERROR], 1, counts)
        self.assertEqual(self.status(doc), STATUS_ERROR)

    def test_dry_run_changes_nothing(self):
        doc = self.save_docs[2]
        self.borrow(doc, save_status=STATUS_SCHEDULED)
        sftp = FakeSFTP()

        counts = self.run_manager([doc], sftp, dry_run=True)

        self.assertEqual(counts["dry_run"], 1, counts)
        self.assertEqual(self.status(doc), STATUS_SCHEDULED)
        self.assertEqual(sftp.files, {})

    def test_pending_and_blank_are_left_alone(self):
        pending, blank = self.save_docs[2], self.save_docs[3]
        self.borrow(pending, save_status=STATUS_PENDING)
        self.borrow(blank, save_status=None)
        sftp = FakeSFTP()

        counts = self.run_manager([pending, blank], sftp)

        self.assertEqual(sum(counts.values()), 0, counts)
        self.assertEqual(self.status(pending), STATUS_PENDING)
        self.assertFalse(self.status(blank))
        self.assertEqual(sftp.files, {})


if __name__ == "__main__":
    unittest.main()
