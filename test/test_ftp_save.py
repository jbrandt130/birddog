# (c) 2026 Jonathan Brandt
# Licensed under the MIT License. See LICENSE file in the project root.

"""
Hermetic unit tests for birddog.ftp_save (FTPSaveManager and target_path).

The SFTP server, the NocoDB backend and the wiki are all faked; nothing touches
the network.
"""

import hashlib
import io
import logging
import os
import time
import unittest
from unittest.mock import patch

from birddog import ftp_save
from birddog.ftp import _content_fp, _FP_CHUNK, _WIKI_GONE, _FingerprintUnavailable
from birddog.ftp_save import (
    FTPSaveManager, SavePathError, target_path, default_filename,
    STATUS_PENDING, STATUS_SCHEDULED, STATUS_ERROR, STATUS_COLLISION, STATUS_COMPLETE,
)


# ---------------------------------------------------------------------------
# Fakes

class FakeStat:
    def __init__(self, size, mtime=1_700_000_000):
        self.st_size = size
        self.st_mtime = mtime


class FakeSFTP:
    """files: {path: bytes}; dirs: set of folder paths ("/" always exists)."""
    def __init__(self, files=None, dirs=None):
        self.files = dict(files or {})
        self.dirs = {"/"} | set(dirs or ())
        for p in self.files:
            self.dirs.add(os.path.dirname(p))
        self.puts = []
        self.fail_put = None          # exception to raise from put()

    def stat(self, path):
        if path in self.files:
            return FakeStat(len(self.files[path]))
        if path in self.dirs:
            return FakeStat(0)
        if os.path.dirname(path) not in self.dirs:
            # what the real server sends when the parent is missing: no errno
            raise OSError(f"Folder not found: {path}")
        raise FileNotFoundError(2, "No such file", path)

    def mkdir(self, path):
        if os.path.dirname(path) not in self.dirs:
            raise FileNotFoundError(2, "No parent", path)
        self.dirs.add(path)

    def put(self, local, remote):
        if self.fail_put:
            raise self.fail_put
        if os.path.dirname(remote) not in self.dirs:
            raise FileNotFoundError(2, "No folder", remote)
        with open(local, "rb") as f:
            self.files[remote] = f.read()
        self.puts.append(remote)

    def rename(self, old, new):
        if new in self.files:
            raise OSError("target exists")
        self.files[new] = self.files.pop(old)

    def remove(self, path):
        self.files.pop(path, None)

    def open(self, path, mode="rb"):
        if path not in self.files:
            raise FileNotFoundError(2, "No such file", path)
        return io.BytesIO(self.files[path])

    def close(self):
        pass


class FakeDB:
    """Documents keyed by url; FTP Site keyed by path; views computed on the fly."""
    def __init__(self, docs):
        self.docs = {}
        for i, d in enumerate(docs, start=1):
            d = dict(d)
            d.setdefault("Id", i)
            self.docs[d["url"]] = d
        self.ftp_rows = {}
        self.links = {}                     # ftp row Id -> set(doc Id)
        self.writes = []
        self.updates = []

    def scan(self, table, limit=100, cursor=None, where=None, fields=None, **kw):
        assert table == "Documents", table
        field, op, value = where
        assert op == "eq", op
        rows = [d for d in self.docs.values() if d.get(field) == value]
        return [dict(r) for r in rows[:limit]], None

    def write(self, table, records):
        single = isinstance(records, dict)
        recs = [records] if single else records
        ids = []
        for r in recs:
            self.writes.append((table, dict(r)))
            if table == "FTP Site":
                row = self.ftp_rows.setdefault(r["path"], {"Id": 1000 + len(self.ftp_rows)})
                row.update(r)
                ids.append(row["Id"])
            else:
                raise AssertionError(table)
        return ids[0] if single else ids

    def update(self, table, records):
        assert table == "Documents", table
        self.updates.append(list(records))
        ids = []
        for r in records:
            if r["url"] not in self.docs:      # never creates, like NocoDBDatabase.update
                ids.append(None)
                continue
            self.writes.append((table, dict(r)))
            self.docs[r["url"]].update(r)
            ids.append(self.docs[r["url"]]["Id"])
        return ids

    def get_links(self, table, field, source):
        return list(self.links.get(source, ()))

    def create_links(self, table, field, source, targets):
        assert (table, field) == ("FTP Site", "source_docs")
        self.links.setdefault(source, set()).update(targets)

    def status(self, url):
        return self.docs[url].get("save_status")


def _wiki_url(name):
    return f"https://commons.wikimedia.org/wiki/File:{name}"


def _doc(name, status=STATUS_SCHEDULED, **extra):
    d = {
        "url": _wiki_url(name),
        "label": "DACHKO/R-5899/4/422",
        "root_label": "DACHKO",
        "filename": "DACHKO-R-5899-4-422",
        "save_status": status,
    }
    d.update(extra)
    return d


def _fp_bytes(data):
    if len(data) <= 2 * _FP_CHUNK:
        return _content_fp(len(data), data, data)
    return _content_fp(len(data), data[:_FP_CHUNK], data[-_FP_CHUNK:])


class _Wiki:
    """Stands in for the wiki: imageinfo, full downloads and range fingerprints."""
    def __init__(self, files):
        self.files = files            # {"File:name": bytes}

    def file_info(self, host, title):
        if title not in self.files:
            return _WIKI_GONE
        data = self.files[title]
        return f"https://upload.example/{title}", len(data), hashlib.sha1(data).hexdigest()

    def fp(self, url):
        title = url.split("/wiki/", 1)[1]
        return _fp_bytes(self.files[title]) if title in self.files else None


def _make_manager(db, sftp, wiki, dry_run=False, root="/"):
    cfg = {"host": "h", "user": "u", "password": "pw", "port": 22,
           "heartbeat_interval": 60, "scan_batch": 50}
    with patch.object(ftp_save, "_load_ftp_config", return_value=cfg):
        mgr = FTPSaveManager(db, dry_run=dry_run, pause=0, root=root)
    mgr._sftp = sftp
    mgr._connected_at = time.monotonic()

    def reconnect():
        mgr._sftp = sftp
        mgr._connected_at = time.monotonic()
    mgr._connect = reconnect

    def download(direct_url, size, sha1):
        title = direct_url.rsplit("/", 1)[1]
        data = wiki.files[title]
        fd, tmp = __import__("tempfile").mkstemp()
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        return tmp, _fp_bytes(data)
    mgr._download = download
    return mgr


class _Base(unittest.TestCase):
    def run_batch(self, docs, wiki_files, sftp=None, dry_run=False, root="/"):
        self.db = FakeDB(docs)
        self.sftp = sftp or FakeSFTP()
        self.wiki = _Wiki(wiki_files)
        self.mgr = _make_manager(self.db, self.sftp, self.wiki, dry_run=dry_run, root=root)
        with patch.object(ftp_save, "_wiki_file_info", side_effect=self.wiki.file_info), \
             patch.object(ftp_save, "_fp_wiki", side_effect=self.wiki.fp):
            lines = []
            handler = logging.Handler()
            handler.emit = lambda record: lines.append(record.getMessage())
            logger = logging.getLogger("birddog.log")
            logger.addHandler(handler)
            try:
                counts = self.mgr.run_batch()
            finally:
                logger.removeHandler(handler)
        self.log = "\n".join(lines)
        return counts


# ---------------------------------------------------------------------------
# target_path

class TargetPathTest(unittest.TestCase):
    def test_example_from_rules(self):
        doc = {"label": "DACHKO/R-5899/4/422", "root_label": "DACHKO"}
        self.assertEqual(target_path(doc), "/DACHKO/DACHKO-R-5899-4-422.pdf")

    def test_filename_override_wins(self):
        doc = {"label": "DACHKO/R-5899/4/422", "root_label": "DACHKO",
               "filename": "DACHKO-R-5899-4-422-t2"}
        self.assertEqual(target_path(doc), "/DACHKO/DACHKO-R-5899-4-422-t2.pdf")

    def test_no_double_pdf_suffix(self):
        doc = {"root_label": "DAVO", "filename": "DAVO-1-2-3.pdf"}
        self.assertEqual(target_path(doc), "/DAVO/DAVO-1-2-3.pdf")

    def test_default_filename(self):
        self.assertEqual(default_filename("/DAVO/1/2/3"), "DAVO-1-2-3")

    def test_missing_root_label(self):
        with self.assertRaises(SavePathError):
            target_path({"label": "X/1", "filename": "X-1"})

    def test_missing_filename_and_label(self):
        with self.assertRaises(SavePathError):
            target_path({"root_label": "DAVO"})

    def test_bad_characters(self):
        for name in ("a/b", "a?b", "a:b", "..", "a\nb"):
            with self.subTest(name=name), self.assertRaises(SavePathError):
                target_path({"root_label": "DAVO", "filename": name})

    def test_cyrillic_rejected(self):
        with self.assertRaises(SavePathError):
            target_path({"root_label": "ДАВО", "filename": "ДАВО-1-2"})


# ---------------------------------------------------------------------------
# FTPSaveManager

class SaveTest(_Base):
    def test_saves_new_file_and_links_it(self):
        data = b"%PDF-1.4 hello"
        counts = self.run_batch([_doc("a.pdf")], {"File:a.pdf": data})
        url = _wiki_url("a.pdf")
        self.assertEqual(counts[STATUS_COMPLETE], 1)
        self.assertEqual(self.db.status(url), STATUS_COMPLETE)
        path = "/DACHKO/DACHKO-R-5899-4-422.pdf"
        self.assertEqual(self.sftp.files[path], data)
        self.assertIn("/DACHKO", self.sftp.dirs)                     # folder created
        self.assertNotIn(path + ".part", self.sftp.files)            # temp name gone
        row = self.db.ftp_rows[path]
        self.assertEqual(row["folder"], "/DACHKO")
        self.assertEqual(row["size"], len(data))
        self.assertEqual(row["content_fp"], _fp_bytes(data))
        self.assertTrue(row["match_checked"])
        self.assertEqual(self.db.links[row["Id"]], {self.db.docs[url]["Id"]})

    def test_large_file_fingerprint(self):
        data = os.urandom(3 * _FP_CHUNK + 17)
        self.run_batch([_doc("big.pdf")], {"File:big.pdf": data})
        row = self.db.ftp_rows["/DACHKO/DACHKO-R-5899-4-422.pdf"]
        self.assertEqual(row["content_fp"], _fp_bytes(data))

    def test_only_scheduled_documents_are_touched(self):
        # pending (waiting for a doc_admin) and blank (imported, already saved
        # under the old process) must be left exactly as they are
        docs = [
            _doc("a.pdf", status=STATUS_PENDING, process_code="save",
                 index_process_type="not_indexed"),
            _doc("b.pdf", status=None, process_code="save",
                 index_process_type="externally_indexed"),
        ]
        counts = self.run_batch(docs, {"File:a.pdf": b"%PDF a", "File:b.pdf": b"%PDF b"})
        self.assertEqual(sum(counts.values()), 0)
        self.assertEqual(self.db.status(_wiki_url("a.pdf")), STATUS_PENDING)
        self.assertIsNone(self.db.status(_wiki_url("b.pdf")))
        self.assertEqual(self.db.writes, [])
        self.assertEqual(self.sftp.puts, [])

    def test_status_write_has_only_url_and_status(self):
        # Documents has no field for the reason; nothing else may be written
        self.run_batch([_doc("a.djvu")], {"File:a.djvu": b"djvu"})
        self.assertEqual(self.db.writes,
                         [("Documents", {"url": _wiki_url("a.djvu"), "save_status": STATUS_ERROR})])

    def test_collision_with_different_file(self):
        path = "/DACHKO/DACHKO-R-5899-4-422.pdf"
        sftp = FakeSFTP(files={path: b"someone else's file"})
        counts = self.run_batch([_doc("a.pdf")], {"File:a.pdf": b"%PDF wiki file"}, sftp)
        self.assertEqual(counts[STATUS_COLLISION], 1)
        self.assertEqual(self.db.status(_wiki_url("a.pdf")), STATUS_COLLISION)
        self.assertEqual(self.sftp.files[path], b"someone else's file")  # untouched
        self.assertEqual(self.sftp.puts, [])

    def test_identical_existing_file_counts_as_complete(self):
        path = "/DACHKO/DACHKO-R-5899-4-422.pdf"
        data = b"%PDF same bytes"
        sftp = FakeSFTP(files={path: data})
        counts = self.run_batch([_doc("a.pdf")], {"File:a.pdf": data}, sftp)
        self.assertEqual(counts[STATUS_COMPLETE], 1)
        self.assertIn("already on server", self.log)
        self.assertEqual(self.sftp.puts, [])
        self.assertIn(path, self.db.ftp_rows)

    def test_non_pdf_is_error(self):
        counts = self.run_batch([_doc("a.djvu")], {"File:a.djvu": b"djvu"})
        self.assertEqual(counts[STATUS_ERROR], 1)
        self.assertIn("conversion", self.log)

    def test_bad_target_is_error(self):
        counts = self.run_batch([_doc("a.pdf", root_label=None)], {"File:a.pdf": b"x"})
        self.assertEqual(counts[STATUS_ERROR], 1)
        self.assertIn("root_label", self.log)

    def test_file_gone_from_wiki_is_error(self):
        counts = self.run_batch([_doc("a.pdf")], {})
        self.assertEqual(counts[STATUS_ERROR], 1)
        self.assertIn("no longer exists", self.log)

    def test_wiki_unavailable_stays_scheduled(self):
        self.db = FakeDB([_doc("a.pdf")])
        self.sftp = FakeSFTP()
        mgr = _make_manager(self.db, self.sftp, _Wiki({}))
        with patch.object(ftp_save, "_wiki_file_info",
                          side_effect=_FingerprintUnavailable("timeout")):
            counts = mgr.run_batch()
        self.assertEqual(counts["retry"], 1)
        self.assertEqual(self.db.status(_wiki_url("a.pdf")), STATUS_SCHEDULED)

    def test_dry_run_changes_nothing(self):
        docs = [
            _doc("a.pdf"),
            _doc("b.pdf", status=None, process_code="save", index_process_type="not_indexed"),
        ]
        counts = self.run_batch(docs, {"File:a.pdf": b"%PDF"}, dry_run=True)
        self.assertEqual(counts["dry_run"], 1)
        self.assertEqual(self.db.writes, [])
        self.assertEqual(self.sftp.files, {})
        self.assertEqual(self.db.status(_wiki_url("a.pdf")), STATUS_SCHEDULED)

    def test_transport_loss_leaves_rest_scheduled(self):
        sftp = FakeSFTP()
        sftp.fail_put = OSError("Socket is closed")
        docs = [_doc("a.pdf"), _doc("b.pdf", filename="DACHKO-other")]
        self.db = FakeDB(docs)
        self.sftp = sftp
        self.wiki = _Wiki({"File:a.pdf": b"%PDF a", "File:b.pdf": b"%PDF b"})
        self.mgr = _make_manager(self.db, sftp, self.wiki)
        self.mgr._connection_alive = lambda: False
        with patch.object(ftp_save, "_wiki_file_info", side_effect=self.wiki.file_info):
            counts = self.mgr.run_batch()
        self.assertEqual(counts["retry"], 2)
        self.assertEqual(self.db.status(_wiki_url("a.pdf")), STATUS_SCHEDULED)
        self.assertEqual(self.db.status(_wiki_url("b.pdf")), STATUS_SCHEDULED)

    def test_two_documents_one_target_second_collides(self):
        docs = [_doc("a.pdf"), _doc("b.pdf")]       # same filename -> same target
        counts = self.run_batch(docs, {"File:a.pdf": b"%PDF a", "File:b.pdf": b"%PDF b"})
        self.assertEqual(counts[STATUS_COMPLETE], 1)
        self.assertEqual(counts[STATUS_COLLISION], 1)


class RootFolderTest(_Base):
    def test_normalize_root(self):
        from birddog.ftp_save import normalize_root
        self.assertEqual(normalize_root("/"), "/")
        self.assertEqual(normalize_root(""), "/")
        self.assertEqual(normalize_root("URD_Database_Test"), "/URD_Database_Test")
        self.assertEqual(normalize_root("/URD_Database_Test/"), "/URD_Database_Test")
        self.assertEqual(normalize_root("/A/B"), "/A/B")
        for bad in ("/../etc", "/A/../B", "/T*", "/тест"):
            with self.assertRaises(SavePathError):
                normalize_root(bad)

    def test_saves_under_root_folder(self):
        data = b"%PDF-1.4 hello"
        sftp = FakeSFTP(dirs={"/URD_Database_Test"})
        counts = self.run_batch([_doc("a.pdf")], {"File:a.pdf": data},
                                sftp=sftp, root="/URD_Database_Test")
        path = "/URD_Database_Test/DACHKO/DACHKO-R-5899-4-422.pdf"
        self.assertEqual(counts[STATUS_COMPLETE], 1)
        self.assertEqual(self.sftp.files[path], data)
        self.assertNotIn("/DACHKO/DACHKO-R-5899-4-422.pdf", self.sftp.files)
        self.assertIn("/URD_Database_Test/DACHKO", self.sftp.dirs)
        self.assertNotIn("/DACHKO", self.sftp.dirs)
        row = self.db.ftp_rows[path]
        self.assertEqual(row["folder"], "/URD_Database_Test/DACHKO")

    def test_dry_run_with_missing_archive_folder(self):
        sftp = FakeSFTP(dirs={"/URD_Database_Test"})
        counts = self.run_batch(
            [_doc("a.pdf")], {"File:a.pdf": b"%PDF"}, sftp=sftp, dry_run=True,
            root="/URD_Database_Test")
        self.assertEqual(counts["dry_run"], 1)
        self.assertIn("would save", self.log)
        self.assertEqual(sftp.dirs, {"/", "/URD_Database_Test"})
        self.assertEqual(sftp.puts, [])

    def test_stat_reraises_other_failures(self):
        class Broken:
            def stat(self, path):
                raise OSError("Failure")
        with self.assertRaises(OSError):
            FTPSaveManager._stat(Broken(), "/A/a.pdf")

    def test_collision_checked_under_root(self):
        # a file at the real top-level path doesn't count; one under the root does
        real = "/DACHKO/DACHKO-R-5899-4-422.pdf"
        test = "/URD_Database_Test" + real
        sftp = FakeSFTP(files={real: b"%PDF other", test: b"%PDF different"})
        counts = self.run_batch([_doc("a.pdf")], {"File:a.pdf": b"%PDF-1.4 hello"},
                                sftp=sftp, root="/URD_Database_Test")
        self.assertEqual(counts[STATUS_COLLISION], 1)
        self.assertEqual(self.sftp.files[real], b"%PDF other")


class CommandLineTest(unittest.TestCase):
    def _parse(self, argv):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "ftp_save_cli", os.path.join(os.path.dirname(__file__), "..", "utility", "ftp_save.py"))
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        return cli.parse_args(argv)

    def test_test_folder_is_the_default(self):
        self.assertEqual(self._parse(["--local"]).root, ftp_save.TEST_ROOT)
        self.assertEqual(self._parse(["--stage"]).root, ftp_save.TEST_ROOT)
        cfg = {"host": "h", "heartbeat_interval": 60}
        with patch.object(ftp_save, "_load_ftp_config", return_value=cfg):
            self.assertEqual(FTPSaveManager(None).root, ftp_save.TEST_ROOT)

    def test_only_prod_reaches_the_live_folders(self):
        for env in ("--local", "--stage"):
            for root in ("/", "", "//", "/DAHMO", "/URD_Database_Test2"):
                with self.subTest(env=env, root=root), self.assertRaises(SystemExit), \
                     patch("sys.stderr", new_callable=io.StringIO):
                    self._parse([env, "--root", root])
        # "..": passes the command line but the manager refuses it
        with self.assertRaises(SavePathError):
            ftp_save.normalize_root(self._parse(["--local", "--root", "/URD_Database_Test/../DAHMO"]).root)

    def test_root_allowed_on_local_and_stage(self):
        self.assertEqual(self._parse(["--local", "--root", "/URD_Database_Test"]).root,
                         "/URD_Database_Test")
        self.assertEqual(self._parse(["--stage", "--root", "/URD_Database_Test"]).root,
                         "/URD_Database_Test")

    def test_root_on_prod_needs_explicit_flag(self):
        with self.assertRaises(SystemExit), \
             patch("sys.stderr", new_callable=io.StringIO):
            self._parse(["--prod", "--root", "/URD_Database_Test"])
        args = self._parse(["--prod", "--root", "/URD_Database_Test", "--allow-root-on-prod"])
        self.assertTrue(args.allow_root_on_prod)
        self.assertEqual(self._parse(["--prod"]).root, "/")


class DownloadTest(unittest.TestCase):
    """The real _download, with requests.get faked."""

    class _Resp:
        def __init__(self, data, status=200):
            self.data, self.status_code = data, status

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def iter_content(self, n):
            for i in range(0, len(self.data), n):
                yield self.data[i:i + n]

    def _mgr(self):
        cfg = {"host": "h", "user": "u", "password": "pw", "port": 22,
               "heartbeat_interval": 60, "scan_batch": 50}
        with patch.object(ftp_save, "_load_ftp_config", return_value=cfg):
            return FTPSaveManager(None, pause=0)

    def test_ok(self):
        data = b"%PDF" * 1000
        with patch.object(ftp_save.requests, "get", return_value=self._Resp(data)):
            tmp, fp = self._mgr()._download("u", len(data), hashlib.sha1(data).hexdigest())
        try:
            with open(tmp, "rb") as f:
                self.assertEqual(f.read(), data)
            self.assertEqual(fp, _fp_bytes(data))
        finally:
            os.unlink(tmp)

    def test_sha1_mismatch(self):
        with patch.object(ftp_save.requests, "get", return_value=self._Resp(b"abc")):
            with self.assertRaises(ValueError):
                self._mgr()._download("u", 3, "0" * 40)

    def test_server_error_is_transient(self):
        with patch.object(ftp_save.requests, "get", return_value=self._Resp(b"", 503)):
            with self.assertRaises(ftp_save._Transient):
                self._mgr()._download("u", 3, None)


if __name__ == "__main__":
    unittest.main()
