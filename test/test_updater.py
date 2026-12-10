import threading
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from birddog.abstract_database import InvalidRecordId
from birddog.task import TaskManager
from birddog.wiki import db_excluded, page_url_from_title
from birddog.database_updater import (
    DatabaseUpdater,
    DatabaseUpdateManager,
    _allowed_doc_link,
    _apply_doc_link_diff,
    _create_links,
    _edit_links,
    _existing_titles,
    _extract_links_from_wiki_parse,
    _form_page_info_from_title,
    _form_simple_page_record,
    _get_linked_doc_urls,
    _get_linked_doc_urls_by_title,
    _has_processing_state,
    _is_category_link,
    _lookup_pages,
    _normalize_title,
    _owning_page_ids,
    _page_urls_from_titles,
    _replace_links,
    _kept_doc_kind,
    _self_link_copy,
    _sniff_suffix,
    _source_from_url,
    _verify_page_link_existence,
    _form_simple_page_record,
    bibliographical_lookup_fields,
    form_document_record,
    is_bibliographical_placement,
    get_child_titles,
    normalize_url,
    scan_child_titles_by_id,
)


_LOOKUP_FIELDS = ["label", "description"]
_LOOKUP_FIELD_MAPPING = {"description": "page_description"}


# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------

class FakeDB:
    """
    Minimal in-memory stand-in for the Database interface, covering only the
    methods database_updater.py actually calls. Not a general-purpose fake -
    just enough surface for each test to configure the exact shape it needs.
    """

    def __init__(self):
        self.lookup_map = {}        # table -> {key: id}
        self.records = {}           # table -> {id: record dict}
        self.links = {}             # (table, field, source) -> set(target ids)
        self.scan_pages = {}          # table -> [(records, has_more), ...]
        self.scan_pages_by_view = {}  # (table, view_name) -> [(records, has_more), ...],
                                       # takes precedence over scan_pages when set - lets a
                                       # test seed two independent scan() sequences against
                                       # the same table (one view-scoped, one not)
        self.scan_links_pages = {}  # (table, field, source) -> [(ids, has_more), ...]
        self.keys = {}              # table -> key field name
        self.create_calls = []
        self.delete_calls = []
        self.write_calls = []
        self.update_calls = []
        self.deleted_keys = set()   # keys update() treats as having no record
        self.get_links_calls = []
        self._next_id = 0

    def key_field_name(self, table_name):
        return self.keys.get(table_name, "Id")

    def lookup(self, table_name, key_set):
        table = self.lookup_map.get(table_name, {})
        if isinstance(key_set, str):
            return table.get(key_set)
        if isinstance(key_set, set):
            return {k: table[k] for k in key_set if k in table}
        return [table.get(k) for k in key_set]

    def read(self, table_name, record_id, fields=None):
        table = self.records.get(table_name, {})
        if isinstance(record_id, str):
            return dict(table.get(record_id, {}))
        return [dict(table[rid]) if rid in table else {} for rid in record_id]

    def write(self, table_name, records):
        self.write_calls.append((table_name, records))
        singleton = isinstance(records, dict)
        if singleton:
            records = [records]
        ids = []
        for rec in records:
            self._next_id += 1
            rid = rec.get("Id") or f"new{self._next_id}"
            self.records.setdefault(table_name, {})[rid] = dict(rec)
            ids.append(rid)
        return ids[0] if singleton else ids

    def update(self, table_name, records):
        # update-only: a key in deleted_keys has no record and is skipped
        self.update_calls.append((table_name, records))
        singleton = isinstance(records, dict)
        if singleton:
            records = [records]
        key_field = "url" if table_name == "Documents" else self.key_field_name(table_name)
        ids = []
        for rec in records:
            key = rec.get(key_field)
            if key in self.deleted_keys:
                ids.append(None)
                continue
            self._next_id += 1
            ids.append(self.lookup_map.get(table_name, {}).get(key) or f"upd{self._next_id}")
        return ids[0] if singleton else ids

    def scan(self, table_name, limit=100, cursor=None, where=None,
             view_name=None, sort=None, fields=None, raw=False, use_v3=False):
        view_key = (table_name, view_name)
        if view_name and view_key in self.scan_pages_by_view:
            pages = self.scan_pages_by_view[view_key]
        else:
            pages = self.scan_pages.get(table_name, [])
        idx = cursor or 0
        if idx >= len(pages):
            return [], None
        records, has_more = pages[idx]
        return records, (idx + 1 if has_more else None)

    def get_links(self, table_name, link_field, source_record, target_ids=None):
        self.get_links_calls.append((table_name, link_field, source_record, target_ids))
        existing = self.links.get((table_name, link_field, source_record), set())
        if target_ids is not None:
            existing = existing & set(target_ids)
        return list(existing)

    def create_links(self, table_name, link_field, source_record, target_records):
        self.create_calls.append((table_name, link_field, source_record, target_records))
        key = (table_name, link_field, source_record)
        existing = self.links.setdefault(key, set())
        if isinstance(target_records, (list, tuple, set)):
            existing.update(target_records)
        else:
            existing.add(target_records)

    def delete_links(self, table_name, link_field, source_record, target_records):
        self.delete_calls.append((table_name, link_field, source_record, target_records))
        key = (table_name, link_field, source_record)
        existing = self.links.setdefault(key, set())
        if isinstance(target_records, (list, tuple, set)):
            existing.difference_update(target_records)
        else:
            existing.discard(target_records)

    def scan_links(self, table_name, link_field, source_record, limit=100, cursor=None):
        key = (table_name, link_field, source_record)
        queue = self.scan_links_pages.get(key, [])
        idx = cursor or 0
        if idx >= len(queue):
            return [], None
        ids, has_more = queue[idx]
        return ids, (idx + 1 if has_more else None)


class FakeKVStore:
    """Minimal in-memory stand-in for AbstractKeyValueStore."""

    def __init__(self):
        self.data = {}

    def insert(self, namespace, key, value):
        self.data[(namespace, key)] = value

    def get(self, namespace, key):
        return self.data[(namespace, key)]

    def remove(self, namespace, key):
        del self.data[(namespace, key)]

    def get_all(self, namespace):
        return [(k[1], v) for k, v in self.data.items() if k[0] == namespace]


def make_updater(db=None):
    return DatabaseUpdater(runtime=SimpleNamespace(database=db or FakeDB()))


def make_manager():
    """Bypasses __init__ (which touches a real KeyValueStore/TaskManager) and
    sets only the attributes exercised by the methods under test."""
    manager = DatabaseUpdateManager.__new__(DatabaseUpdateManager)
    manager._state_lock = threading.RLock()
    manager._state_store = FakeKVStore()
    manager._location_manager = None
    return manager


# ---------------------------------------------------------------------------
# Pure helper functions
# ---------------------------------------------------------------------------

class TestNormalizeUrl(unittest.TestCase):
    def test_lowercases_scheme_and_host(self):
        self.assertEqual(
            normalize_url("HTTPS://Example.ORG/path"),
            "https://example.org/path",
        )

    def test_decodes_percent_encoded_unicode_path(self):
        url = "https://uk.wikisource.org/wiki/%D0%90%D1%80%D1%85%D1%96%D0%B2:%D0%94%D0%90%D0%9E%D0%9E/1"
        self.assertEqual(
            normalize_url(url),
            "https://uk.wikisource.org/wiki/Архів:ДАОО/1",
        )

    def test_wikisource_file_maps_to_commons(self):
        expected = "https://commons.wikimedia.org/wiki/File:Тест.pdf"
        for url in (
            "https://uk.wikisource.org/wiki/Файл:Тест.pdf",
            "https://uk.wikisource.org/wiki/File:Тест.pdf",
            "https://uk.wikisource.org/wiki/file:Тест.pdf",
            "https://uk.wikisource.org/wiki/Зображення:Тест.pdf",
            "https://uk.wikisource.org/wiki/Image:Тест.pdf",
            "http://UK.Wikisource.org/wiki/%D0%A4%D0%B0%D0%B9%D0%BB:%D0%A2%D0%B5%D1%81%D1%82.pdf",
        ):
            with self.subTest(url=url):
                self.assertEqual(normalize_url(url), expected)

    def test_commons_file_url_is_unchanged(self):
        url = "https://commons.wikimedia.org/wiki/File:Тест.pdf"
        self.assertEqual(normalize_url(url), url)

    def test_wikisource_non_file_pages_are_not_mapped(self):
        for url in (
            "https://uk.wikisource.org/wiki/Архів:ДАОО/1",
            "https://uk.wikisource.org/wiki/Категорія:Тест",
            "https://uk.wikisource.org/wiki/Файлова_система",  # main namespace, no ":"
            "https://uk.wikisource.org/wiki/Файл:",           # empty file name
        ):
            with self.subTest(url=url):
                self.assertTrue(normalize_url(url).startswith("https://uk.wikisource.org/"))

    def test_other_wikisource_languages_are_not_mapped(self):
        url = "https://en.wikisource.org/wiki/File:X.pdf"
        self.assertEqual(normalize_url(url), url)

    def test_wikisource_file_mapping_keeps_question_mark_in_name(self):
        # "?" inside a wiki file name is split off as a query by urlparse; the
        # mapping must carry it over so form_document_record can re-join it
        self.assertEqual(
            normalize_url("https://uk.wikisource.org/wiki/Файл:Чи_так?).pdf"),
            "https://commons.wikimedia.org/wiki/File:Чи_так?).pdf",
        )

    def test_namespaced_title_whitespace_follows_mediawiki(self):
        # "[[c:File: X.pdf]]" names the same file as "File:X.pdf": MediaWiki
        # treats spaces/underscores alike, trims them and collapses runs
        expected = "https://commons.wikimedia.org/wiki/File:350-58_Inwentarz_wsi.pdf"
        for url in (
            "https://commons.wikimedia.org/wiki/File:_350-58_Inwentarz_wsi.pdf",
            "https://commons.wikimedia.org/wiki/File: 350-58 Inwentarz wsi.pdf",
            "https://commons.wikimedia.org/wiki/File:350-58__Inwentarz  wsi.pdf_",
            "https://commons.wikimedia.org/wiki/File:350-58%20_Inwentarz_wsi.pdf",
            "https://uk.wikisource.org/wiki/Файл: 350-58 Inwentarz wsi.pdf",
        ):
            with self.subTest(url=url):
                self.assertEqual(normalize_url(url), expected)

    def test_title_whitespace_rule_only_for_known_namespaces(self):
        # outside a recognized wiki namespace the path is not a wiki title
        self.assertEqual(
            normalize_url("https://example.org/wiki/_a__b_"),
            "https://example.org/wiki/_a__b_",
        )
        self.assertEqual(
            normalize_url("https://example.org/files/a  b.pdf"),
            "https://example.org/files/a%20%20b.pdf",
        )

    def test_idempotent(self):
        for url in (
            "https://uk.wikisource.org/wiki/Файл:Тест 1.pdf",
            "https://uk.wikisource.org/wiki/Архів:ДАОО/1",
            "https://commons.wikimedia.org/wiki/file:X.pdf",
            "https://example.org/a%20b",
        ):
            with self.subTest(url=url):
                once = normalize_url(url)
                self.assertEqual(normalize_url(once), once)

    def test_reencodes_unsafe_characters(self):
        # a literal (unencoded) '#' in the input is parsed as a URL fragment
        # delimiter and dropped, not preserved as a path character - so to
        # exercise the path re-encoding, feed already-percent-encoded input
        # (e.g. a filename that legitimately contains '#'/'?'/space)
        self.assertEqual(
            normalize_url("https://example.org/a%20b%23c%3Fd"),
            "https://example.org/a%20b%23c%3Fd",
        )

    def test_unencoded_hash_starts_a_fragment_which_is_dropped(self):
        self.assertEqual(
            normalize_url("https://example.org/a b#c?d"),
            "https://example.org/a%20b",
        )

    def test_drops_fragment_keeps_query(self):
        self.assertEqual(
            normalize_url("https://example.org/path?x=1#frag"),
            "https://example.org/path?x=1",
        )


class TestSourceFromUrl(unittest.TestCase):
    def test_commons(self):
        self.assertEqual(_source_from_url("https://commons.wikimedia.org/wiki/File:x"), "commons")
        self.assertEqual(_source_from_url("https://wikimedia.org/x"), "commons")

    def test_wikisource(self):
        self.assertEqual(_source_from_url("https://uk.wikisource.org/wiki/x"), "wikisource")
        self.assertEqual(_source_from_url("https://wikisource.org/x"), "wikisource")

    def test_neither(self):
        self.assertIsNone(_source_from_url("https://example.org/x"))


class TestFormDocumentRecord(unittest.TestCase):
    def test_wikisource_file_url_becomes_commons_record(self):
        rec = form_document_record("https://uk.wikisource.org/wiki/Файл:Foo bar.pdf")
        # commons title, so the metadata fetch (commons API, chosen from the
        # url's host) gets a title commons understands; underscored, the same
        # form the metadata fetch writes back
        self.assertEqual(rec["title"], "File:Foo_bar.pdf")
        self.assertEqual(rec["url"], "https://commons.wikimedia.org/wiki/File:Foo_bar.pdf")
        self.assertEqual(rec["domain"], "commons.wikimedia.org")
        self.assertEqual(rec["wikisource_url"], "https://uk.wikisource.org/wiki/Файл:Foo_bar.pdf")

    def test_wikisource_url_keeps_the_prefix_as_linked(self):
        # wikisource_url is normalized with the pre-existing rules only, which
        # treat "File:" and "Файл:" as distinct namespaces
        rec = form_document_record("https://uk.wikisource.org/wiki/file:Foo.pdf")
        self.assertEqual(rec["url"], "https://commons.wikimedia.org/wiki/File:Foo.pdf")
        self.assertEqual(rec["wikisource_url"], "https://uk.wikisource.org/wiki/File:Foo.pdf")

    def test_wikisource_file_question_mark_in_name(self):
        rec = form_document_record("https://uk.wikisource.org/wiki/Файл:Чи так?).pdf")
        self.assertEqual(rec["title"], "File:Чи_так?).pdf")
        self.assertEqual(rec["url"], "https://commons.wikimedia.org/wiki/File:Чи_так%3F).pdf")
        self.assertEqual(rec["wikisource_url"], "https://uk.wikisource.org/wiki/Файл:Чи_так%3F).pdf")

    def test_semicolon_in_file_name_is_kept(self):
        # urlparse would take everything after ";" as path parameters and cut
        # the title there (ДАЧкО 18-1-288)
        name = "ДАЧкО_18-1-288_Статистические_ведомости;_удостоверения..._(1904).pdf"
        rec = form_document_record(f"https://uk.wikisource.org/wiki/Файл:{name}")
        self.assertEqual(rec["title"], f"File:{name}")
        self.assertEqual(rec["url"], f"https://commons.wikimedia.org/wiki/File:{name}")
        self.assertEqual(rec["wikisource_url"], f"https://uk.wikisource.org/wiki/Файл:{name}")

    def test_all_link_forms_give_the_same_record_url(self):
        urls = {
            form_document_record(u)["url"]
            for u in (
                "https://commons.wikimedia.org/wiki/File:ДАОО 1-2-3.pdf",
                "https://uk.wikisource.org/wiki/Файл:ДАОО_1-2-3.pdf",
                "https://uk.wikisource.org/wiki/File:ДАОО_1-2-3.pdf",
            )
        }
        self.assertEqual(urls, {"https://commons.wikimedia.org/wiki/File:ДАОО_1-2-3.pdf"})

    def test_space_after_namespace_gives_same_record_url(self):
        # AGAD pages link some files as "[[c:File: X.pdf]]"; that and the
        # wikisource thumbnail of "X.pdf" must land on one record
        urls = {
            form_document_record(u)["url"]
            for u in (
                "https://commons.wikimedia.org/wiki/File: Інвентар_містечка_Мошни,_1746_рік.pdf",
                "https://commons.wikimedia.org/wiki/File:_Інвентар_містечка_Мошни,_1746_рік.pdf",
                "https://uk.wikisource.org/wiki/Файл:Інвентар_містечка_Мошни,_1746_рік.pdf",
            )
        }
        self.assertEqual(
            urls, {"https://commons.wikimedia.org/wiki/File:Інвентар_містечка_Мошни,_1746_рік.pdf"})

    def test_commons_file_url_has_no_wikisource_url(self):
        rec = form_document_record("https://commons.wikimedia.org/wiki/File:Foo.pdf")
        self.assertEqual(rec["url"], "https://commons.wikimedia.org/wiki/File:Foo.pdf")
        self.assertNotIn("wikisource_url", rec)

    def test_wikisource_non_file_page_stays_on_wikisource(self):
        rec = form_document_record("https://uk.wikisource.org/wiki/Архів:ДАОО/1")
        self.assertEqual(rec["url"], "https://uk.wikisource.org/wiki/Архів:ДАОО/1")
        self.assertNotIn("wikisource_url", rec)

    def test_non_wiki_recognized_document_suffix(self):
        rec = form_document_record("https://example.org/files/report.pdf")
        self.assertEqual(rec["url"], "https://example.org/files/report.pdf")
        self.assertEqual(rec["domain"], "example.org")
        self.assertEqual(rec["title"], "report.pdf")

    def test_wiki_path_on_non_wiki_host(self):
        # /wiki/ path but not a wikisource/wikimedia host -> falls into the
        # generic branch: url kept as-is, no wiki canonicalization
        rec = form_document_record("https://example.org/wiki/Some Page")
        self.assertEqual(rec["url"], "https://example.org/wiki/Some%20Page")
        self.assertEqual(rec["domain"], "example.org")
        self.assertNotIn("wikisource_url", rec)

    def test_unrecognized_suffix_falls_back_to_url_as_title(self):
        rec = form_document_record("https://example.org/some/page")
        self.assertEqual(rec["title"], "https://example.org/some/page")


class TestSniffSuffix(unittest.TestCase):
    def test_document_suffix(self):
        self.assertEqual(_sniff_suffix("foo.pdf"), "document")
        self.assertEqual(_sniff_suffix("foo.PDF"), "document")

    def test_image_suffix(self):
        self.assertEqual(_sniff_suffix("foo.jpg"), "image")

    def test_unknown_suffix(self):
        self.assertIsNone(_sniff_suffix("foo.html"))
        self.assertIsNone(_sniff_suffix("foo"))

    def test_ignores_query_string(self):
        self.assertEqual(_sniff_suffix("https://example.org/foo.pdf?x=1"), "document")


class TestAllowedDocLink(unittest.TestCase):
    def test_blocklisted_link_rejected(self):
        self.assertFalse(_allowed_doc_link("https://familysearch.org/thing"))

    def test_normal_link_allowed(self):
        self.assertTrue(_allowed_doc_link("https://example.org/thing.pdf"))

    def test_openstreetmap_link_rejected(self):
        self.assertFalse(_allowed_doc_link("https://www.openstreetmap.org/?mlat=46.4825&mlon=30.7233"))

    def test_state_archive_site_pages_rejected(self):
        self.assertFalse(_allowed_doc_link("https://ck.archives.gov.ua/"))
        self.assertFalse(_allowed_doc_link("https://ck.archives.gov.ua/?type=static&p=ocyfrovani_opysy_fondiv"))
        self.assertFalse(_allowed_doc_link("https://archives.gov.ua/fondy"))

    def test_state_archive_site_files_allowed(self):
        self.assertTrue(_allowed_doc_link("https://ck.archives.gov.ua/files/2019-11-28-3085.pdf"))
        self.assertTrue(_allowed_doc_link("https://dn.archives.gov.ua/fondy/reestr_do_1917.pdf"))
        # a lookalike host is not the archives' domain
        self.assertTrue(_allowed_doc_link("https://notarchives.gov.ua/page"))


class TestBibliographicalPlacement(unittest.TestCase):
    INVENTORY = "https://commons.wikimedia.org/wiki/File:ДАОО_фонд_18_опис_2.pdf"

    @staticmethod
    def page(level, root_title="Архів:ДАОО"):
        return {"level": level, "url": f"https://uk.wikisource.org/wiki/{root_title}/18/2"}

    def test_file_on_opus_or_fond_pages_only(self):
        for levels in (["opus"], ["fond"], ["fond", "opus"]):
            pages = [self.page(lv) for lv in levels]
            self.assertTrue(is_bibliographical_placement(self.INVENTORY, pages), levels)

    def test_any_case_owner_disqualifies(self):
        self.assertFalse(is_bibliographical_placement(
            self.INVENTORY, [self.page("opus"), self.page("case")]))
        self.assertFalse(is_bibliographical_placement(self.INVENTORY, [self.page("case")]))

    def test_archive_page_or_no_owner_disqualifies(self):
        self.assertFalse(is_bibliographical_placement(self.INVENTORY, [self.page("archive")]))
        self.assertFalse(is_bibliographical_placement(self.INVENTORY, []))

    def test_aggregator_owner_disqualifies(self):
        # aggregator pages (e.g. Гео) sit at fond depth but link real case files
        self.assertFalse(is_bibliographical_placement(
            self.INVENTORY, [self.page("fond", root_title="Архів:Гео")]))

    def test_external_document_file_counts(self):
        url = "https://archive.od.gov.ua/wp-content/old-files/EL_ARH/F/0037_11_DAOO.djvu"
        self.assertTrue(is_bibliographical_placement(url, [self.page("opus")]))

    def test_web_pages_and_self_links_do_not_count(self):
        for url in ("https://archive.od.gov.ua/",
                    "https://archive.od.gov.ua/main/arhiv/metryka-fond-37/",
                    "https://commons.wikimedia.org/w/index.php?title=X",
                    "https://uk.wikisource.org/wiki/Архів:ДАОО/37"):
            self.assertFalse(is_bibliographical_placement(url, [self.page("opus")]), url)


class TestBibliographicalLookupFields(unittest.TestCase):
    INVENTORY = "https://commons.wikimedia.org/wiki/File:ДАОО_фонд_18_опис_2.pdf"
    OPUS = [{"level": "opus", "root_label": "DAOO"}]

    def test_new_or_blank_doc_is_marked(self):
        for code in (None, "", "new"):
            fields = bibliographical_lookup_fields(
                {"url": self.INVENTORY, "process_code": code}, self.OPUS)
            self.assertEqual(fields, {"doc_type": ["Bibliographical"], "process_code": "reject"}, code)

    def test_pending_location_is_cleared(self):
        fields = bibliographical_lookup_fields(
            {"url": self.INVENTORY, "process_code": "new", "location_status": "pending"}, self.OPUS)
        self.assertIn("location_status", fields)
        self.assertIsNone(fields["location_status"])

    def test_finished_location_is_kept(self):
        fields = bibliographical_lookup_fields(
            {"url": self.INVENTORY, "location_status": "found"}, self.OPUS)
        self.assertNotIn("location_status", fields)

    def test_curated_codes_are_left_alone(self):
        for doc in ({"process_code": "check"}, {"process_code": "reject"},
                    {"doc_type": ["Vitals"]}, {"OLD_process_code": "P1"}, {"OLD_doc_type": "V"}):
            self.assertEqual(bibliographical_lookup_fields({"url": self.INVENTORY, **doc}, self.OPUS),
                             {}, doc)

    def test_case_owner_leaves_doc_alone(self):
        pages = self.OPUS + [{"level": "case", "root_label": "DAOO"}]
        self.assertEqual(bibliographical_lookup_fields({"url": self.INVENTORY}, pages), {})


class TestRefreshDocLookupsBibliographical(unittest.TestCase):
    INVENTORY = "https://commons.wikimedia.org/wiki/File:ДАОО_фонд_18_опис_2.pdf"
    CASE_FILE = "https://commons.wikimedia.org/wiki/File:ДАОО_39-3-1.pdf"

    def test_finding_aid_marked_and_case_file_not(self):
        db = FakeDB()
        db.scan_pages_by_view[("Documents", "BD:Need Page Lookups")] = [([
            {"Id": "d1", "url": self.INVENTORY, "owning_pages": ["p1"],
             "process_code": "new", "location_status": "pending"},
            {"Id": "d2", "url": self.CASE_FILE, "owning_pages": ["p2"],
             "process_code": "new", "location_status": "pending"},
        ], False)]
        db.records["Pages"] = {
            "p1": {"Id": "p1", "level": "opus", "label": "DAOO/18/2", "root_label": "DAOO"},
            "p2": {"Id": "p2", "level": "case", "label": "DAOO/39/3/1", "root_label": "DAOO"},
        }
        make_updater(db).refresh_doc_lookups()

        _, updates = db.update_calls[-1]
        by_url = {u["url"]: u for u in updates}
        self.assertEqual(by_url[self.INVENTORY]["process_code"], "reject")
        self.assertEqual(by_url[self.INVENTORY]["doc_type"], ["Bibliographical"])
        self.assertIsNone(by_url[self.INVENTORY]["location_status"])
        self.assertEqual(by_url[self.INVENTORY]["lookup_status"], "valid")
        self.assertNotIn("process_code", by_url[self.CASE_FILE])
        self.assertNotIn("location_status", by_url[self.CASE_FILE])


class TestIsCategoryLink(unittest.TestCase):
    def test_category(self):
        self.assertTrue(_is_category_link("Категорія:Foo"))

    def test_non_category(self):
        self.assertFalse(_is_category_link("Архів:Foo"))


class TestPageUrlsFromTitles(unittest.TestCase):
    def test_list(self):
        result = _page_urls_from_titles(["A/B"])
        self.assertEqual(len(result), 1)
        self.assertTrue(result[0].endswith("A/B"))

    def test_set(self):
        result = _page_urls_from_titles({"A/B"})
        self.assertIsInstance(result, set)

    def test_str(self):
        result = _page_urls_from_titles("A/B")
        self.assertIsInstance(result, str)

    def test_invalid_type_raises(self):
        with self.assertRaises(TypeError):
            _page_urls_from_titles(123)


class TestFormSimplePageRecord(unittest.TestCase):
    def test_structure(self):
        rec = _form_simple_page_record("Архів:ДАЖО/Д")
        for field in ("title", "url", "label", "root_label", "level", "seq_label"):
            self.assertIn(field, rec)
        self.assertEqual(rec["source_type"], "wiki")
        self.assertEqual(rec["availability"], "linked")
        self.assertTrue(rec["url"].startswith("http"))


class TestExtractLinksFromWikiParse(unittest.TestCase):
    TITLE = "Архів:ДАЖО/Д/1/74/1"

    def test_children_parent_category_and_internal_links(self):
        parse = {
            "links": [
                {"*": f"{self.TITLE}/2", "exists": True},           # child
                {"*": "Архів:ДАЖО/Д/1/74", "exists": True},          # parent
                {"*": "Категорія:Щось", "exists": True},             # category
                {"*": "Файл:Other.pdf", "exists": True},             # plain internal doc link
            ],
            "images": [
                "Файл:Embedded.pdf",   # document -> included
                "Файл:Photo.jpg",      # image, not document -> excluded
            ],
            "iwlinks": [
                {"*": "commons thing", "url": "https://commons.wikimedia.org/wiki/File:X"},
                {"*": "other wiki", "url": "https://en.wikipedia.org/wiki/Y"},
            ],
            "externallinks": ["https://example.org/z"],
        }

        result = _extract_links_from_wiki_parse(self.TITLE, parse)

        self.assertEqual([c["title"] for c in result["children"]], [f"{self.TITLE}/2"])
        self.assertEqual(result["parent"]["title"], "Архів:ДАЖО/Д/1/74")
        # category links are matched on the raw title (before namespace canonicalization
        # prepends "Архів:" to anything without a recognized archive-namespace alias)
        self.assertEqual([c["title"] for c in result["category_links"]], ["Архів:Категорія:Щось"])

        internal_titles = {item["title"] for item in result["internal_links"]}
        # links sourced from parse["links"] go through canonicalize_title, which
        # prepends the archive namespace since "Файл" isn't a recognized alias;
        # links sourced from parse["images"] are built directly and keep the
        # bare "Файл:" prefix (see the two different construction paths above)
        self.assertIn("Архів:Файл:Other.pdf", internal_titles)
        self.assertIn("Файл:Embedded.pdf", internal_titles)
        self.assertNotIn("Файл:Photo.jpg", internal_titles)

        self.assertEqual(len(result["commons_links"]), 1)
        self.assertEqual(result["commons_links"][0]["url"], "https://commons.wikimedia.org/wiki/File:X")
        self.assertEqual(len(result["interwiki_links"]), 1)
        self.assertEqual(result["external_links"], ["https://example.org/z"])

    def test_no_parent_for_unrecognized_archive_root(self):
        # parent_title() raises for an unrecognized root; _safe_parent_title
        # swallows it, so no link should ever match as "parent"
        parse = {"links": [{"*": "Архів:ДАЖО/Д/1/74", "exists": True}]}
        result = _extract_links_from_wiki_parse("Test:Unrecognized/Root", parse)
        self.assertIsNone(result["parent"])

    def test_bare_image_filename_gets_wikisource_canonical_namespace(self):
        # parse["images"] entries are bare filenames with no namespace prefix at
        # all (per MediaWiki's own API behavior). This function only ever runs
        # against uk.wikisource.org pages, whose canonical File-namespace title
        # is the localized "Файл:", not the English "File:" -- prefixing with
        # "File:" here previously produced a title that disagreed with the one
        # _fetch_mediawiki_file_metadata later writes back from the API, and the
        # two paths fought over the same Document row's title on every update.
        parse = {"images": ["Bare.pdf"]}
        result = _extract_links_from_wiki_parse(self.TITLE, parse)
        internal_titles = {item["title"] for item in result["internal_links"]}
        self.assertIn("Файл:Bare.pdf", internal_titles)
        self.assertNotIn("File:Bare.pdf", internal_titles)


# ---------------------------------------------------------------------------
# DB-backed helper functions (module level)
# ---------------------------------------------------------------------------

def _fake_query_info(existing):
    """fetch_url stand-in for action=query&prop=info: titles in `existing`
    (MediaWiki display form, spaces) are returned as present, others missing."""
    calls = []

    def fake_fetch_url(url, data=None, **kwargs):
        calls.append(data["titles"].split("|"))
        pages = {}
        for i, t in enumerate(data["titles"].split("|")):
            display = t.replace("_", " ")
            page = {"ns": 116, "title": display}
            if display not in existing:
                page["missing"] = ""
            pages[str(-1 - i) if "missing" in page else str(100 + i)] = page
        return {"query": {"pages": pages}}

    return fake_fetch_url, calls


class TestPageLinkExistence(unittest.TestCase):
    """action=parse stopped flagging existing links with "exists" (uk.wikisource,
    MediaWiki 1.47.0-wmf.24, Oct 2026); existence now comes from action=query."""

    def test_existing_titles_filters_missing(self):
        fake, _ = _fake_query_info({"Архів:ДАОО/4/107"})
        with patch("birddog.database_updater.fetch_url", fake):
            result = _existing_titles(["Архів:ДАОО/4/107", "Архів:ДАОО/4/1"])
        self.assertEqual(result, {"Архів:ДАОО/4/107"})

    def test_existing_titles_chunks_requests(self):
        titles = [f"Архів:ДАОО/4/{i}" for i in range(120)]
        fake, calls = _fake_query_info(set())
        with patch("birddog.database_updater.fetch_url", fake):
            _existing_titles(titles, chunk_size=50)
        self.assertEqual([len(c) for c in calls], [50, 50, 20])

    def test_verify_sets_exists_from_query_not_parse(self):
        links = {
            "parent": {"title": "Архів:ДАОО/Д", "exists": False},
            "children": [
                {"title": "Архів:ДАОО/4/107", "exists": False},  # parse says missing; it isn't
                {"title": "Архів:ДАОО/4/1", "exists": True},     # parse says present; it isn't
            ],
        }
        fake, _ = _fake_query_info({"Архів:ДАОО/Д", "Архів:ДАОО/4/107"})
        with patch("birddog.database_updater.fetch_url", fake):
            _verify_page_link_existence(links)
        self.assertTrue(links["parent"]["exists"])
        self.assertEqual(
            {c["title"]: c["exists"] for c in links["children"]},
            {"Архів:ДАОО/4/107": True, "Архів:ДАОО/4/1": False},
        )

    def test_verify_no_links_makes_no_request(self):
        fake, calls = _fake_query_info(set())
        with patch("birddog.database_updater.fetch_url", fake):
            _verify_page_link_existence({"parent": None, "children": []})
        self.assertEqual(calls, [])

    def test_page_info_children_follow_live_existence(self):
        # parse output as returned since wmf.24: no "exists" key on any link
        raw = {"parse": {
            "title": "Архів:ДАОО/4",
            "pageid": 1,
            "links": [
                {"ns": 116, "*": "Архів:ДАОО/4/107"},
                {"ns": 116, "*": "Архів:ДАОО/4/1"},
            ],
        }}
        fake, _ = _fake_query_info({"Архів:ДАОО/4/107"})
        with patch("birddog.database_updater._get_links", return_value=raw), \
             patch("birddog.database_updater.fetch_url", fake), \
             patch("birddog.database_updater._get_latest_mod_date", return_value=None):
            info = _form_page_info_from_title("Архів:ДАОО/4")
        existing_children = [c["title"] for c in info["links"]["children"] if c["exists"]]
        self.assertEqual(existing_children, ["Архів:ДАОО/4/107"])


class TestEditLinks(unittest.TestCase):
    def setUp(self):
        self.db = FakeDB()
        self.db.links[("Pages", "children", "p1")] = {"a", "b"}

    def test_replace_no_change_is_noop(self):
        added, removed = _replace_links(self.db, "Pages", "children", "p1", ["a", "b"])
        self.assertEqual((added, removed), (set(), set()))
        self.assertEqual(self.db.create_calls, [])
        self.assertEqual(self.db.delete_calls, [])

    def test_replace_deletes_and_recreates_full_set(self):
        added, removed = _replace_links(self.db, "Pages", "children", "p1", ["b", "c"])
        self.assertEqual(added, {"c"})
        self.assertEqual(removed, {"a"})
        # replace mode deletes all existing targets, then writes the full new set
        self.assertEqual(set(self.db.delete_calls[0][3]), {"a", "b"})
        self.assertEqual(set(self.db.create_calls[0][3]), {"b", "c"})

    def test_replace_accepts_scalar_target(self):
        _replace_links(self.db, "Pages", "children", "p1", "z")
        self.assertEqual(set(self.db.create_calls[0][3]), {"z"})

    def test_create_only_skips_when_subset_of_existing(self):
        added, removed = _create_links(self.db, "Pages", "children", "p1", ["a"])
        self.assertEqual((added, removed), (set(), set()))
        self.assertEqual(self.db.create_calls, [])
        self.assertEqual(self.db.delete_calls, [])

    def test_create_only_adds_without_deleting(self):
        added, removed = _create_links(self.db, "Pages", "children", "p1", ["a", "c"])
        self.assertEqual(added, {"c"})
        self.assertEqual(removed, set())
        self.assertEqual(self.db.delete_calls, [])
        self.assertEqual(len(self.db.create_calls), 1)

    def test_create_only_checks_existence_of_requested_targets_only(self):
        # a non-replacing edit only needs to know which requested targets are
        # already linked; fetching the source's full link set is what made
        # linking each child of a ~2000-child opis page to its parent page
        # through all ~2000 existing children every time
        _create_links(self.db, "Pages", "children", "p1", ["a", "c"])
        self.assertEqual(len(self.db.get_links_calls), 1)
        self.assertEqual(set(self.db.get_links_calls[0][3]), {"a", "c"})

    def test_replace_fetches_full_link_set(self):
        # replace mode must see every existing link to know what to remove
        _replace_links(self.db, "Pages", "children", "p1", ["b", "c"])
        self.assertEqual(len(self.db.get_links_calls), 1)
        self.assertIsNone(self.db.get_links_calls[0][3])


class TestHasProcessingState(unittest.TestCase):
    def test_blank_record_has_no_state(self):
        self.assertFalse(_has_processing_state({"url": "https://x", "owning_pages": []}))

    def test_blank_string_and_zero_are_not_state(self):
        rec = {"comments": "", "pages_processed": 0, "OLD_doc_type": None}
        self.assertFalse(_has_processing_state(rec))

    def test_any_populated_field_counts(self):
        self.assertTrue(_has_processing_state({"processor": "Juliana"}))
        self.assertTrue(_has_processing_state({"pages_processed": 3}))
        self.assertTrue(_has_processing_state({"comments": "reviewed"}))

    def test_unrelated_fields_do_not_count(self):
        self.assertFalse(_has_processing_state({"url": "https://x", "sha1_hash": "abc"}))


class TestOwningPageIds(unittest.TestCase):
    def test_expands_nested_link_dicts_to_ids(self):
        # this is the actual shape db.read() returns for a link field --
        # regression test for a prior crash (set() on a list of dicts raises
        # "unhashable type: 'dict'")
        doc_rec = {"owning_pages": [{"Id": 730331, "title": "ГАДА/354"},
                                     {"Id": 730332, "title": "ГАДА/354/25"}]}
        self.assertEqual(_owning_page_ids(doc_rec), {730331, 730332})

    def test_missing_field_is_empty(self):
        self.assertEqual(_owning_page_ids({}), set())

    def test_empty_list_is_empty(self):
        self.assertEqual(_owning_page_ids({"owning_pages": []}), set())

    def test_none_is_empty(self):
        self.assertEqual(_owning_page_ids({"owning_pages": None}), set())


class TestApplyDocLinkDiff(unittest.TestCase):
    def setUp(self):
        self.db = FakeDB()
        self.db.links[("Pages", "doc_links", "p1")] = {"d1", "d2"}

    def test_deletes_removed_and_creates_added(self):
        added, removed = _apply_doc_link_diff(
            self.db, "Pages", "doc_links", "p1", {"d3"}, {"d1"})
        self.assertEqual((added, removed), ({"d3"}, {"d1"}))
        self.assertEqual(self.db.delete_calls, [("Pages", "doc_links", "p1", ["d1"])])
        self.assertEqual(self.db.create_calls, [("Pages", "doc_links", "p1", ["d3"])])
        self.assertEqual(self.db.links[("Pages", "doc_links", "p1")], {"d2", "d3"})

    def test_no_op_when_both_sets_empty(self):
        _apply_doc_link_diff(self.db, "Pages", "doc_links", "p1", set(), set())
        self.assertEqual(self.db.create_calls, [])
        self.assertEqual(self.db.delete_calls, [])

    def test_add_only_skips_delete_call(self):
        _apply_doc_link_diff(self.db, "Pages", "doc_links", "p1", {"d3"}, set())
        self.assertEqual(self.db.delete_calls, [])
        self.assertEqual(len(self.db.create_calls), 1)


class TestGetLinkedDocUrls(unittest.TestCase):
    def test_unknown_title_raises(self):
        db = FakeDB()
        with self.assertRaises(ValueError):
            _get_linked_doc_urls(db, "Архів:Unknown/1")

    def test_no_linked_docs_returns_empty(self):
        db = FakeDB()
        url = _page_urls_from_titles("Архів:ДАЖО/Д")
        db.lookup_map["Pages"] = {url: "p1"}
        self.assertEqual(_get_linked_doc_urls(db, "Архів:ДАЖО/Д"), [])

    def test_filters_missing_urls(self):
        db = FakeDB()
        url = _page_urls_from_titles("Архів:ДАЖО/Д")
        db.lookup_map["Pages"] = {url: "p1"}
        db.links[("Pages", "doc_links", "p1")] = {"d1", "d2"}
        db.records["Documents"] = {
            "d1": {"url": "https://example.org/d1.pdf"},
            "d2": {},  # missing url -> filtered out
        }
        self.assertEqual(_get_linked_doc_urls(db, "Архів:ДАЖО/Д"), ["https://example.org/d1.pdf"])


class TestGetLinkedDocUrlsByTitle(unittest.TestCase):
    def setUp(self):
        self.db = FakeDB()
        self.titles = ["Архів:ДАЖО/Д", "Архів:ДАЖО/Р", "Архів:Unknown/1"]
        url_d, url_r = _page_urls_from_titles(self.titles[:2])
        self.db.lookup_map["Pages"] = {url_d: "p1", url_r: "p2"}
        self.db.links[("Pages", "doc_links", "p1")] = {"d1", "d2"}
        self.db.links[("Pages", "doc_links", "p2")] = {"d2", "d3"}
        self.db.records["Documents"] = {
            "d1": {"url": "https://x/1"},
            "d2": {"url": "https://x/2"},
            "d3": {},  # missing url -> filtered out
        }
        self.lookup_calls = []
        self.read_calls = []
        lookup, read = self.db.lookup, self.db.read
        self.db.lookup = lambda table, keys: self.lookup_calls.append(table) or lookup(table, keys)
        self.db.read = lambda table, ids, fields=None: self.read_calls.append(list(ids)) or read(table, ids, fields)

    def test_maps_each_known_title_to_its_doc_urls(self):
        result = _get_linked_doc_urls_by_title(self.db, self.titles)
        self.assertEqual(set(result), {"Архів:ДАЖО/Д", "Архів:ДАЖО/Р"})  # unknown omitted
        self.assertEqual(sorted(result["Архів:ДАЖО/Д"]), ["https://x/1", "https://x/2"])
        self.assertEqual(result["Архів:ДАЖО/Р"], ["https://x/2"])

    def test_one_lookup_and_one_read_for_all_titles(self):
        _get_linked_doc_urls_by_title(self.db, self.titles)
        self.assertEqual(self.lookup_calls, ["Pages"])
        self.assertEqual(len(self.read_calls), 1)
        # shared doc d2 is read once
        self.assertEqual(sorted(self.read_calls[0]), ["d1", "d2", "d3"])

    def test_no_linked_docs_skips_read(self):
        self.db.links.clear()
        result = _get_linked_doc_urls_by_title(self.db, self.titles[:2])
        self.assertEqual(result, {"Архів:ДАЖО/Д": [], "Архів:ДАЖО/Р": []})
        self.assertEqual(self.read_calls, [])


class TestLookupPages(unittest.TestCase):
    def test_converts_titles_to_urls_before_lookup(self):
        db = FakeDB()
        url = _page_urls_from_titles("Архів:ДАЖО/Д")
        db.lookup_map["Pages"] = {url: "p1"}
        result = _lookup_pages(db, ["Архів:ДАЖО/Д"])
        self.assertEqual(result, ["p1"])


class TestScanChildTitlesById(unittest.TestCase):
    def test_single_page_single_parent(self):
        db = FakeDB()
        db.scan_links_pages[("Pages", "children", "p1")] = [(["c1", "c2"], False)]
        db.records["Pages"] = {"c1": {"title": "T1"}, "c2": {"title": "T2"}}

        titles, cursor = scan_child_titles_by_id(db, ["p1"], limit=100)
        self.assertEqual(titles, ["T1", "T2"])
        self.assertIsNone(cursor)

    def test_resumes_across_pages_at_limit_boundary(self):
        db = FakeDB()
        db.scan_links_pages[("Pages", "children", "p1")] = [
            (["c1", "c2", "c3"], True),
            (["c4", "c5", "c6"], False),
        ]
        db.records["Pages"] = {f"c{i}": {"title": f"T{i}"} for i in range(1, 7)}

        titles, cursor = scan_child_titles_by_id(db, ["p1"], limit=3)
        self.assertEqual(titles, ["T1", "T2", "T3"])
        self.assertIsNotNone(cursor)

        more_titles, cursor2 = scan_child_titles_by_id(db, ["p1"], limit=3, cursor=cursor)
        self.assertEqual(more_titles, ["T4", "T5", "T6"])
        self.assertIsNone(cursor2)

    def test_skips_falsy_parent_ids(self):
        db = FakeDB()
        db.scan_links_pages[("Pages", "children", "p1")] = [(["c1"], False)]
        db.records["Pages"] = {"c1": {"title": "T1"}}

        titles, cursor = scan_child_titles_by_id(db, [None, "p1"], limit=100)
        self.assertEqual(titles, ["T1"])
        self.assertIsNone(cursor)

    def test_invalid_cursor_raises_invalid_record_id(self):
        db = FakeDB()
        with self.assertRaises(InvalidRecordId):
            scan_child_titles_by_id(db, ["p1"], cursor=object())


class TestGetChildTitles(unittest.TestCase):
    def test_looks_up_parents_and_dedupes_children(self):
        db = FakeDB()
        parent_url = _page_urls_from_titles("Архів:ДАЖО/Д")
        db.lookup_map["Pages"] = {parent_url: "p1"}
        db.scan_links_pages[("Pages", "children", "p1")] = [(["c1", "c2"], False)]
        db.records["Pages"] = {"c1": {"title": "T1"}, "c2": {"title": "T1"}}  # duplicate title

        result = get_child_titles(db, ["Архів:ДАЖО/Д"])
        self.assertEqual(result, ["T1"])


# ---------------------------------------------------------------------------
# DatabaseUpdater
# ---------------------------------------------------------------------------

class TestSetDocLookupFields(unittest.TestCase):
    """
    Unit tests for DatabaseUpdater._set_doc_lookup_fields, which refresh_doc_lookups
    uses to decide which Documents get lookup_status="valid" plus copied-over page
    metadata (label, description, ...).

    Regression coverage for: a Document with no owning page yet must NOT be marked
    "valid" - doing so drops it out of the "BD:Need Page Lookups" view before it is
    ever actually linked, permanently stranding it with empty metadata.
    """

    def setUp(self):
        self.updater = DatabaseUpdater(runtime=None)

    def test_linked_doc_marked_valid_with_metadata(self):
        doc_map = {"d1": {"Id": "d1", "url": "https://example.org/d1"}}
        page_map = {"p1": {"Id": "p1", "label": "Some Label", "description": "Some Description"}}
        owner_map = {"d1": ["p1"]}

        updates = self.updater._set_doc_lookup_fields(
            doc_map, page_map, owner_map, _LOOKUP_FIELDS, _LOOKUP_FIELD_MAPPING
        )

        self.assertEqual(len(updates), 1)
        update = updates[0]
        self.assertEqual(update["url"], "https://example.org/d1")
        self.assertEqual(update["lookup_status"], "valid")
        self.assertEqual(update["label"], "Some Label")
        self.assertEqual(update["page_description"], "Some Description")

    def test_unlinked_doc_is_not_marked_valid(self):
        # d1 has no owning page yet (e.g. just created via a manual spreadsheet
        # paste, before the link to its Page record was made)
        doc_map = {"d1": {"Id": "d1", "url": "https://example.org/d1"}}
        page_map = {}
        owner_map = {"d1": []}

        updates = self.updater._set_doc_lookup_fields(
            doc_map, page_map, owner_map, _LOOKUP_FIELDS, _LOOKUP_FIELD_MAPPING
        )

        self.assertEqual(updates, [])

    def test_mixed_batch_only_updates_linked_docs(self):
        doc_map = {
            "d1": {"Id": "d1", "url": "https://example.org/d1"},
            "d2": {"Id": "d2", "url": "https://example.org/d2"},
        }
        page_map = {"p1": {"Id": "p1", "label": "Label 1", "description": "Desc 1"}}
        owner_map = {"d1": ["p1"], "d2": []}

        updates = self.updater._set_doc_lookup_fields(
            doc_map, page_map, owner_map, _LOOKUP_FIELDS, _LOOKUP_FIELD_MAPPING
        )

        updated_urls = {u["url"] for u in updates}
        self.assertEqual(updated_urls, {"https://example.org/d1"})


class TestOwnerIds(unittest.TestCase):
    def setUp(self):
        self.updater = DatabaseUpdater(runtime=None)

    def test_get_owner_ids_defaults_missing_to_empty_list(self):
        result = self.updater._get_owner_ids([{"Id": "d1"}, {"Id": "d2", "owning_pages": ["p1"]}])
        self.assertEqual(result, {"d1": [], "d2": ["p1"]})


class TestSelectOwningPage(unittest.TestCase):
    """
    Unit tests for DatabaseUpdater._select_owning_page, which picks the single
    "winning" owning page for a Document linked to more than one Page, so that
    every copied-over lookup field (label, root_label, level, ...) consistently
    describes the same page instead of being reduced independently per field.

    Precedence: archive priority (a "primary" archive beats a cross-cutting
    aggregator like Inventarium) -> deepest/most specific label within that archive
    -> numerically-aware ("631/2" before "631/10") ordering among remaining ties.
    """

    def setUp(self):
        self.updater = DatabaseUpdater(runtime=None)

    def test_no_owners_returns_none(self):
        self.assertIsNone(self.updater._select_owning_page([], {}))

    def test_skips_dangling_links(self):
        page_map = {"p1": {"label": "L1", "root_label": "L1", "seq_label": "L1"}}
        result = self.updater._select_owning_page(["p1", "p_deleted"], page_map)
        self.assertEqual(result, page_map["p1"])

    def test_all_dangling_returns_none(self):
        self.assertIsNone(self.updater._select_owning_page(["p_deleted"], {}))

    def test_prefers_primary_archive_over_aggregator(self):
        page_map = {
            "p_inventarium": {
                # deeper than the DAKO page, so only archive priority can
                # make DAKO win
                "url": "https://uk.wikisource.org/wiki/Архів:Інвентаріум/Київська_губернія/1/2/3",
                "label": "Inventarium/Kyyivska_huberniya/1/2/3", "root_label": "Inventarium",
                "seq_label": "Inventarium/Kyyivska_huberniya/00000001/00000002/00000003",
            },
            "p_dako": {
                "url": "https://uk.wikisource.org/wiki/Архів:ДАКО/1/325",
                "label": "DAKO/1/325", "root_label": "DAKO",
                "seq_label": "DAKO/00000001/00000325",
            },
        }
        result = self.updater._select_owning_page(["p_inventarium", "p_dako"], page_map)
        self.assertEqual(result, page_map["p_dako"])

    def test_importer_row_falls_back_to_root_label(self):
        # an importer "Document without a page" row has the document as its
        # url; its root_label still places it (here: the aggregator Гео)
        page_map = {
            "p_heo": {
                "url": "https://drive.google.com/file/d/abc/view",
                "label": "Heo/1/2/3", "root_label": "Heo",
                "seq_label": "Heo/00000001/00000002/00000003",
            },
            "p_dako": {
                "url": "https://uk.wikisource.org/wiki/Архів:ДАКО/1/325",
                "label": "DAKO/1/325", "root_label": "DAKO",
                "seq_label": "DAKO/00000001/00000325",
            },
        }
        result = self.updater._select_owning_page(["p_heo", "p_dako"], page_map)
        self.assertEqual(result, page_map["p_dako"])

    def test_aggregator_is_known_by_title_not_label(self):
        # a renamed aggregator (new root_label) still loses to a primary archive
        page_map = {
            "p_revizki": {
                "url": "https://uk.wikisource.org/wiki/Архів:Ревізькі_казки_Київської_губернії/1/2/3",
                "label": "Wiki-Kyiv-Revisions/1/2/3", "root_label": "Wiki-Kyiv-Revisions",
                "seq_label": "Wiki-Kyiv-Revisions/00000001/00000002/00000003",
            },
            "p_dako": {
                "url": "https://uk.wikisource.org/wiki/Архів:ДАКО/1/325",
                "label": "DAKO/1/325", "root_label": "DAKO",
                "seq_label": "DAKO/00000001/00000325",
            },
        }
        result = self.updater._select_owning_page(["p_revizki", "p_dako"], page_map)
        self.assertEqual(result, page_map["p_dako"])

    def test_prefers_deeper_label_within_same_archive(self):
        page_map = {
            "p_opus": {
                "label": "TSDAVO/5/2", "root_label": "TSDAVO",
                "seq_label": "TSDAVO/00000005/00000002",
            },
            "p_case": {
                "label": "TSDAVO/5/2/656", "root_label": "TSDAVO",
                "seq_label": "TSDAVO/00000005/00000002/00000656",
            },
        }
        result = self.updater._select_owning_page(["p_opus", "p_case"], page_map)
        self.assertEqual(result, page_map["p_case"])

    def test_numeric_aware_tiebreak_among_equal_depth(self):
        # plain lexicographic comparison of "DAIFO/631/10" vs "DAIFO/631/2"
        # would (wrongly) put "10" before "2"; seq_label zero-pads digit runs
        # so the numeric ordering comes out right
        page_map = {
            "p_10": {
                "label": "DAIFO/631/10", "root_label": "DAIFO",
                "seq_label": "DAIFO/00000631/00000010",
            },
            "p_2": {
                "label": "DAIFO/631/2", "root_label": "DAIFO",
                "seq_label": "DAIFO/00000631/00000002",
            },
        }
        result = self.updater._select_owning_page(["p_10", "p_2"], page_map)
        self.assertEqual(result, page_map["p_2"])


class TestUpdateDocRecordsFromRecords(unittest.TestCase):
    def setUp(self):
        self.db = FakeDB()
        self.updater = make_updater(self.db)

    def test_new_doc_is_written(self):
        doc_records = {"https://x/1": {"url": "https://x/1", "title": "1"}}
        changed = self.updater._update_doc_records_from_records(doc_records, update_doc_metadata=False)
        self.assertTrue(changed)
        self.assertEqual(len(self.db.write_calls), 1)

    def test_unchanged_doc_is_not_written(self):
        self.db.lookup_map["Documents"] = {"https://x/1": "d1"}
        self.db.records["Documents"] = {"d1": {"Id": "d1", "url": "https://x/1", "title": "1",
                                               "process_code": "check"}}
        doc_records = {"https://x/1": {"url": "https://x/1", "title": "1"}}

        changed = self.updater._update_doc_records_from_records(doc_records, update_doc_metadata=False)
        self.assertFalse(changed)
        self.assertEqual(self.db.write_calls, [])

    def test_changed_field_triggers_write(self):
        self.db.lookup_map["Documents"] = {"https://x/1": "d1"}
        self.db.records["Documents"] = {"d1": {"Id": "d1", "url": "https://x/1", "title": "old"}}
        doc_records = {"https://x/1": {"url": "https://x/1", "title": "new"}}

        changed = self.updater._update_doc_records_from_records(doc_records, update_doc_metadata=False)
        self.assertTrue(changed)
        self.assertEqual(len(self.db.write_calls), 1)

    def test_wikisource_and_commons_links_collapse_to_one_write(self):
        # a case page links the same file as "c:File:X" (commons) and as an
        # embedded "Файл:X" thumbnail (wikisource); whichever order they arrive
        # in, one record is written and it keeps the wikisource link
        for order in ((0, 1), (1, 0)):
            with self.subTest(order=order):
                db = FakeDB()
                updater = make_updater(db)
                raw = [
                    "https://commons.wikimedia.org/wiki/File:X.pdf",
                    "https://uk.wikisource.org/wiki/Файл:X.pdf",
                ]
                raw = [raw[i] for i in order]
                doc_records = {u: form_document_record(u) for u in raw}

                updater._update_doc_records_from_records(doc_records, update_doc_metadata=False)

                self.assertEqual(len(db.write_calls), 1)
                table, written = db.write_calls[0]
                self.assertEqual(table, "Documents")
                self.assertEqual(len(written), 1)
                self.assertEqual(written[0]["url"], "https://commons.wikimedia.org/wiki/File:X.pdf")
                self.assertEqual(written[0]["wikisource_url"], "https://uk.wikisource.org/wiki/Файл:X.pdf")

    def test_allow_create_false_skips_unknown_url(self):
        # regression test for WikiDocTracker minting new orphan Documents: an
        # unmatched url must be silently dropped, not written, when creation
        # is disallowed on this call path.
        doc_records = {"https://x/1": {"url": "https://x/1", "title": "1"}}
        changed = self.updater._update_doc_records_from_records(
            doc_records, update_doc_metadata=False, allow_create=False)
        self.assertFalse(changed)
        self.assertEqual(self.db.write_calls, [])

    def test_allow_create_false_still_updates_known_doc(self):
        # the guard only blocks creation of new rows -- updates to a doc that
        # already resolves by url must still go through.
        self.db.lookup_map["Documents"] = {"https://x/1": "d1"}
        self.db.records["Documents"] = {"d1": {"Id": "d1", "url": "https://x/1", "title": "old"}}
        doc_records = {"https://x/1": {"url": "https://x/1", "title": "new"}}

        changed = self.updater._update_doc_records_from_records(
            doc_records, update_doc_metadata=False, allow_create=False)
        self.assertTrue(changed)
        self.assertEqual(len(self.db.write_calls), 1)


    def test_new_doc_is_queued_for_location_inference(self):
        doc_records = {"https://x/1": {"url": "https://x/1", "title": "1"}}
        self.updater._update_doc_records_from_records(doc_records, update_doc_metadata=False)
        _, written = self.db.write_calls[0]
        self.assertEqual(written[0]["location_status"], "pending")

    def test_updated_doc_is_not_requeued_for_location_inference(self):
        # an existing doc keeps whatever location_status it has (blank for
        # older and imported docs, or a finished status)
        self.db.lookup_map["Documents"] = {"https://x/1": "d1"}
        self.db.records["Documents"] = {"d1": {"Id": "d1", "url": "https://x/1", "title": "old"}}
        doc_records = {"https://x/1": {"url": "https://x/1", "title": "new"}}
        self.updater._update_doc_records_from_records(doc_records, update_doc_metadata=False)
        _, written = self.db.write_calls[0]
        self.assertNotIn("location_status", written[0])


    # --- process_code workflow state ---

    def _write_existing(self, **fields):
        self.db.lookup_map["Documents"] = {"https://x/1": "d1"}
        self.db.records["Documents"] = {"d1": {"Id": "d1", "url": "https://x/1", "title": "1", **fields}}
        doc_records = {"https://x/1": {"url": "https://x/1", "title": "1"}}
        self.updater._update_doc_records_from_records(doc_records, update_doc_metadata=False)
        return self.db.write_calls

    def test_new_doc_gets_process_code_new(self):
        doc_records = {"https://x/1": {"url": "https://x/1", "title": "1"}}
        self.updater._update_doc_records_from_records(doc_records, update_doc_metadata=False)
        _, written = self.db.write_calls[0]
        self.assertEqual(written[0]["process_code"], "new")

    def test_blank_unimported_doc_is_marked_new_even_if_unchanged(self):
        calls = self._write_existing(process_code=None, OLD_process_code=None, last_imported=None)
        self.assertEqual(len(calls), 1)
        _, written = calls[0]
        self.assertEqual(written[0]["process_code"], "new")
        self.assertIn("last_birddog_update", written[0])

    def test_existing_process_code_is_kept(self):
        self.assertEqual(self._write_existing(process_code="review"), [])

    def test_old_process_code_blocks_new(self):
        # imported with a code that had no new equivalent: blank on purpose
        self.assertEqual(self._write_existing(OLD_process_code="C3"), [])

    def test_imported_doc_with_blank_codes_is_marked_new_and_relooked_up(self):
        # the spreadsheet row had no process code at all: unprocessed, like a new doc;
        # its page lookups re-run so a finding aid still ends up Bibliographical/reject
        calls = self._write_existing(last_imported="2026-11-13", availability="linked")
        _, written = calls[0]
        self.assertEqual(written[0]["process_code"], "new")
        self.assertEqual(written[0]["lookup_status"], "invalid")

    def test_unimported_new_doc_keeps_its_lookup_status(self):
        _, written = self._write_existing(process_code=None)[0]
        self.assertNotIn("lookup_status", written[0])

    def test_doc_without_a_file_is_not_marked_new(self):
        for availability in ("unlinked", "redlinked", "error"):
            self.db.write_calls.clear()
            self.assertEqual(self._write_existing(last_imported="2026-11-13", availability=availability), [])

    def test_changed_doc_with_process_code_does_not_get_new(self):
        self.db.lookup_map["Documents"] = {"https://x/1": "d1"}
        self.db.records["Documents"] = {"d1": {"Id": "d1", "url": "https://x/1", "title": "old",
                                               "process_code": "save"}}
        doc_records = {"https://x/1": {"url": "https://x/1", "title": "new"}}
        self.updater._update_doc_records_from_records(doc_records, update_doc_metadata=False)
        _, written = self.db.write_calls[0]
        self.assertNotIn("process_code", written[0])


    # --- content change under a known url ---

    def _refresh(self, current, fresh):
        self.db.lookup_map["Documents"] = {"https://x/1": "d1"}
        self.db.records["Documents"] = {"d1": {"Id": "d1", "url": "https://x/1", "title": "1",
                                               "process_code": "save", **current}}
        doc_records = {"https://x/1": {"url": "https://x/1", "title": "1", **fresh}}
        self.updater._update_doc_records_from_records(doc_records, update_doc_metadata=False)
        return [rec for _, recs in self.db.write_calls for rec in recs]

    def test_sha1_change_flags_anomaly(self):
        written = self._refresh({"sha1_hash": "aaa"}, {"sha1_hash": "bbb"})
        self.assertEqual(len(written), 1)
        self.assertIs(written[0]["anomaly"], True)
        self.assertEqual(written[0]["anomaly_comment"], "Document content changed")
        self.assertEqual(written[0]["sha1_hash"], "bbb")
        self.assertIs(written[0]["dupes_checked"], False)  # recheck under the new hash
        self.assertNotIn("process_code", written[0])

    def test_sha1_change_on_duplicate_only_flags_anomaly(self):
        written = self._refresh({"sha1_hash": "aaa", "process_code": "duplicate",
                                 "is_duplicate": 1, "num_duplicates": 0},
                                {"sha1_hash": "bbb"})
        self.assertIs(written[0]["anomaly"], True)
        self.assertEqual(written[0]["anomaly_comment"],
                         "Document content changed (part of a duplicate group, as a duplicate)")
        self.assertNotIn("dupes_checked", written[0])
        self.assertNotIn("process_code", written[0])

    def test_sha1_change_on_prevailing_doc_only_flags_anomaly(self):
        written = self._refresh({"sha1_hash": "aaa", "is_duplicate": 0, "num_duplicates": 2},
                                {"sha1_hash": "bbb"})
        self.assertIs(written[0]["anomaly"], True)
        self.assertEqual(written[0]["anomaly_comment"],
                         "Document content changed (part of a duplicate group, as the prevailing document)")
        self.assertNotIn("dupes_checked", written[0])
        self.assertEqual(self.db.create_calls, [])
        self.assertEqual(self.db.delete_calls, [])

    def test_sha1_change_appends_to_existing_comment(self):
        written = self._refresh({"sha1_hash": "aaa", "anomaly": True, "anomaly_comment": "pages out of order"},
                                {"sha1_hash": "bbb"})
        self.assertEqual(written[0]["anomaly_comment"], "pages out of order; Document content changed")

    def test_sha1_change_note_is_not_repeated(self):
        written = self._refresh({"sha1_hash": "aaa", "anomaly": True,
                                 "anomaly_comment": "Document content changed"},
                                {"sha1_hash": "bbb"})
        self.assertEqual(written[0]["anomaly_comment"], "Document content changed")

    def test_same_sha1_is_not_an_anomaly(self):
        self.assertEqual(self._refresh({"sha1_hash": "aaa"}, {"sha1_hash": "aaa"}), [])

    def test_first_sha1_is_not_an_anomaly(self):
        # metadata arriving for the first time is not a content change
        written = self._refresh({"sha1_hash": None}, {"sha1_hash": "aaa"})
        self.assertEqual(len(written), 1)
        self.assertNotIn("anomaly", written[0])
        self.assertNotIn("dupes_checked", written[0])

    def test_missing_fresh_sha1_is_not_an_anomaly(self):
        # e.g. the file is unlinked and no metadata came back
        written = self._refresh({"sha1_hash": "aaa"}, {"availability": "unlinked"})
        self.assertNotIn("anomaly", written[0])

    def test_new_doc_is_not_an_anomaly(self):
        doc_records = {"https://x/1": {"url": "https://x/1", "title": "1", "sha1_hash": "aaa"}}
        self.updater._update_doc_records_from_records(doc_records, update_doc_metadata=False)
        _, written = self.db.write_calls[0]
        self.assertNotIn("anomaly", written[0])


class TestLinkHashDuplicates(unittest.TestCase):
    """
    link_hash_duplicates() makes two independent scan() sequences against
    "Documents" in one call: a view-scoped scan for the unchecked batch, and
    a plain where=("sha1_hash","in",...) scan for each hash's full group.
    Both start at cursor=None, and FakeDB.scan() indexes pages purely by
    cursor (not call order), so a single scan_pages["Documents"] list can't
    represent both sequences - seed the view-scoped batch via
    scan_pages_by_view and the group lookup via plain scan_pages.
    """

    def setUp(self):
        self.db = FakeDB()
        self.updater = make_updater(self.db)

    def _seed(self, unchecked_page, group_page):
        self.db.scan_pages_by_view[("Documents", "BD:Need Dupe Check")] = [
            (unchecked_page, False),
        ]
        self.db.scan_pages["Documents"] = [
            (group_page, False),
        ]

    def test_empty_batch_returns_false_noop(self):
        self.db.scan_pages_by_view[("Documents", "BD:Need Dupe Check")] = [([], False)]
        result = self.updater.link_hash_duplicates()
        self.assertFalse(result)
        self.assertEqual(self.db.update_calls, [])
        self.assertEqual(self.db.write_calls, [])
        self.assertEqual(self.db.create_calls, [])

    def test_unique_hash_doc_gets_marked_checked_no_links(self):
        rec = {"Id": "d1", "url": "https://x/1", "sha1_hash": "h1"}
        self._seed([rec], [rec])

        result = self.updater.link_hash_duplicates()

        self.assertTrue(result)
        self.assertEqual(self.db.create_calls, [])
        _, updates = self.db.update_calls[0]
        self.assertEqual(updates, [{"url": "https://x/1", "dupes_checked": True}])

    def test_fresh_group_of_two_new_docs(self):
        d1 = {"Id": "d1", "url": "https://x/1", "sha1_hash": "hA"}
        d2 = {"Id": "d2", "url": "https://x/2", "sha1_hash": "hA"}
        self._seed([d1, d2], [d1, d2])

        result = self.updater.link_hash_duplicates()

        self.assertTrue(result)
        self.assertEqual(self.db.links[("Documents", "duplicates", "d1")], {"d2"})
        self.assertEqual(self.db.links[("Documents", "duplicate_of", "d2")], {"d1"})
        self.assertNotIn(("Documents", "duplicates", "d2"), self.db.links)
        self.assertNotIn(("Documents", "duplicate_of", "d1"), self.db.links)
        urls_checked = {u["url"] for _, updates in self.db.update_calls for u in updates}
        self.assertEqual(urls_checked, {"https://x/1", "https://x/2"})
        codes = {u["url"]: u.get("process_code") for _, updates in self.db.update_calls for u in updates}
        self.assertEqual(codes, {"https://x/1": None, "https://x/2": "duplicate"})

    def test_new_doc_joins_already_linked_group(self):
        self.db.links[("Documents", "duplicates", "d1")] = {"d2"}
        self.db.links[("Documents", "duplicate_of", "d2")] = {"d1"}
        d1 = {"Id": "d1", "url": "https://x/1", "sha1_hash": "hA"}
        d2 = {"Id": "d2", "url": "https://x/2", "sha1_hash": "hA"}
        d3 = {"Id": "d3", "url": "https://x/3", "sha1_hash": "hA"}
        self._seed([d3], [d1, d2, d3])

        result = self.updater.link_hash_duplicates()

        self.assertTrue(result)
        self.assertEqual(self.db.links[("Documents", "duplicates", "d1")], {"d2", "d3"})
        self.assertEqual(self.db.links[("Documents", "duplicate_of", "d3")], {"d1"})
        self.assertEqual(self.db.links[("Documents", "duplicate_of", "d2")], {"d1"})
        _, updates = self.db.update_calls[0]
        # every duplicate_of member of a touched group is (re)marked duplicate
        self.assertCountEqual(updates, [
            {"url": "https://x/3", "dupes_checked": True, "process_code": "duplicate"},
            {"url": "https://x/2", "process_code": "duplicate"},
        ])

    def test_primary_can_be_an_already_checked_older_member(self):
        # d1 has the lower Id (created earlier) but is only now getting its
        # hash; d9 has a higher Id but was already checked as hash-unique (no
        # group, no links) in an earlier cycle, before d1 had a hash at all.
        # d1 becomes primary by min(Id) even though d9 is the "older" record.
        d1 = {"Id": "d1", "url": "https://x/1", "sha1_hash": "hA"}
        d9 = {"Id": "d9", "url": "https://x/9", "sha1_hash": "hA"}
        self._seed([d1], [d1, d9])

        result = self.updater.link_hash_duplicates()

        self.assertTrue(result)
        self.assertEqual(self.db.links[("Documents", "duplicates", "d1")], {"d9"})
        self.assertEqual(self.db.links[("Documents", "duplicate_of", "d9")], {"d1"})
        _, updates = self.db.update_calls[0]
        self.assertCountEqual(updates, [
            {"url": "https://x/1", "dupes_checked": True},
            {"url": "https://x/9", "process_code": "duplicate"},
        ])

    def test_mixed_batch_grouped_and_ungrouped(self):
        d1 = {"Id": "d1", "url": "https://x/1", "sha1_hash": "hA"}
        d2 = {"Id": "d2", "url": "https://x/2", "sha1_hash": "hA"}
        d3 = {"Id": "d3", "url": "https://x/3", "sha1_hash": "hB"}
        self._seed([d1, d2, d3], [d1, d2, d3])

        result = self.updater.link_hash_duplicates()

        self.assertTrue(result)
        self.assertEqual(self.db.links[("Documents", "duplicates", "d1")], {"d2"})
        self.assertNotIn(("Documents", "duplicates", "d3"), self.db.links)
        self.assertNotIn(("Documents", "duplicate_of", "d3"), self.db.links)
        urls_checked = {u["url"] for _, updates in self.db.update_calls for u in updates}
        self.assertEqual(urls_checked, {"https://x/1", "https://x/2", "https://x/3"})
        self.assertEqual(self.db.write_calls, [])  # bookkeeping goes through update()
        codes = {u["url"]: u.get("process_code") for _, updates in self.db.update_calls for u in updates}
        self.assertEqual(codes, {"https://x/1": None, "https://x/2": "duplicate", "https://x/3": None})


    # --- imported records prevail ---

    def _updates_by_url(self):
        result = {}
        for _, updates in self.db.update_calls:
            for u in updates:
                result.setdefault(u["url"], {}).update(u)
        return result

    def test_imported_doc_prevails_over_lower_id(self):
        d1 = {"Id": "d1", "url": "https://x/1", "sha1_hash": "hA"}
        d2 = {"Id": "d2", "url": "https://x/2", "sha1_hash": "hA",
              "last_imported": "2026-11-14", "process_code": "save"}
        self._seed([d1, d2], [d1, d2])

        self.updater.link_hash_duplicates()

        self.assertEqual(self.db.links[("Documents", "duplicates", "d2")], {"d1"})
        self.assertEqual(self.db.links[("Documents", "duplicate_of", "d1")], {"d2"})
        updates = self._updates_by_url()
        self.assertEqual(updates["https://x/1"]["process_code"], "duplicate")
        self.assertNotIn("process_code", updates["https://x/2"])

    def test_imported_non_prevailing_keeps_code_and_is_flagged(self):
        d1 = {"Id": "d1", "url": "https://x/1", "sha1_hash": "hA",
              "last_imported": "2026-11-14", "process_code": "save"}
        d2 = {"Id": "d2", "url": "https://x/2", "sha1_hash": "hA",
              "last_imported": "2026-11-14", "process_code": "check",
              "anomaly_comment": "formerly C3 process code"}
        self._seed([d1, d2], [d1, d2])

        self.updater.link_hash_duplicates()

        self.assertEqual(self.db.links[("Documents", "duplicate_of", "d2")], {"d1"})
        updates = self._updates_by_url()
        self.assertNotIn("process_code", updates["https://x/2"])
        self.assertIs(updates["https://x/2"]["anomaly"], True)
        self.assertEqual(updates["https://x/2"]["anomaly_comment"],
                         "formerly C3 process code; hash duplicate of https://x/1")
        self.assertNotIn("anomaly", updates["https://x/1"])

    def test_imported_duplicate_does_not_prevail_and_is_not_flagged(self):
        # the spreadsheet already marked d1 a duplicate (DP)
        d1 = {"Id": "d1", "url": "https://x/1", "sha1_hash": "hA",
              "last_imported": "2026-11-14", "process_code": "duplicate"}
        d2 = {"Id": "d2", "url": "https://x/2", "sha1_hash": "hA",
              "last_imported": "2026-11-14", "process_code": "save"}
        self._seed([d1, d2], [d1, d2])

        self.updater.link_hash_duplicates()

        self.assertEqual(self.db.links[("Documents", "duplicates", "d2")], {"d1"})
        self.assertEqual(self._updates_by_url()["https://x/1"], {"url": "https://x/1", "dupes_checked": True})

    def test_existing_prevailing_doc_is_kept(self):
        # d5 already prevails; an imported doc with a lower Id joining later
        # does not take over
        self.db.links[("Documents", "duplicates", "d5")] = {"d6"}
        d1 = {"Id": "d1", "url": "https://x/1", "sha1_hash": "hA",
              "last_imported": "2026-11-14", "process_code": "save"}
        d5 = {"Id": "d5", "url": "https://x/5", "sha1_hash": "hA", "num_duplicates": 1}
        d6 = {"Id": "d6", "url": "https://x/6", "sha1_hash": "hA", "process_code": "duplicate"}
        self._seed([d1], [d1, d5, d6])

        self.updater.link_hash_duplicates()

        self.assertEqual(self.db.links[("Documents", "duplicates", "d5")], {"d1", "d6"})
        self.assertEqual(self.db.links[("Documents", "duplicate_of", "d1")], {"d5"})
        updates = self._updates_by_url()
        self.assertNotIn("process_code", updates["https://x/1"])
        self.assertEqual(updates["https://x/1"]["anomaly_comment"], "hash duplicate of https://x/5")
        # d6 is already "duplicate": nothing to write
        self.assertNotIn("https://x/6", updates)

    def test_hash_duplicate_note_is_not_repeated(self):
        d1 = {"Id": "d1", "url": "https://x/1", "sha1_hash": "hA", "num_duplicates": 1,
              "last_imported": "2026-11-14", "process_code": "save"}
        d2 = {"Id": "d2", "url": "https://x/2", "sha1_hash": "hA",
              "last_imported": "2026-11-14", "process_code": "save",
              "anomaly": True, "anomaly_comment": "hash duplicate of https://x/1"}
        self._seed([d2], [d1, d2])

        self.updater.link_hash_duplicates()

        self.assertEqual(self._updates_by_url()["https://x/2"], {"url": "https://x/2", "dupes_checked": True})


class TestUpdateDocRecordsValidation(unittest.TestCase):
    def setUp(self):
        self.updater = make_updater()

    def test_rejects_non_string_input(self):
        with self.assertRaises(ValueError):
            self.updater.update_doc_records(123)

    def test_empty_input_returns_false_without_db_access(self):
        self.assertFalse(self.updater.update_doc_records([]))

    def test_string_input_is_wrapped(self):
        # should not raise; single url is accepted same as a one-element list
        result = self.updater.update_doc_records(
            "https://example.org/x.pdf", update_doc_metadata=False, allow_create=True)
        self.assertTrue(result)

    def test_defaults_to_disallowing_creation(self):
        # regression test: update_doc_records() is the entry point used by
        # WikiDocTracker and missing-metadata refresh, neither of which should
        # ever be able to create a new Document record -- allow_create must
        # default to False so an unknown url is silently dropped, not written.
        result = self.updater.update_doc_records("https://example.org/x.pdf", update_doc_metadata=False)
        self.assertFalse(result)


class TestGetDocsWithMissingMetadata(unittest.TestCase):
    def test_extracts_urls_from_scan(self):
        db = FakeDB()
        db.scan_pages["Documents"] = [([{"url": "https://x/1"}, {"url": "https://x/2"}], False)]
        updater = make_updater(db)
        self.assertEqual(
            updater.get_docs_with_missing_metadata(), ["https://x/1", "https://x/2"]
        )


class TestCollectTranslations(unittest.TestCase):
    def test_paginates_and_filters(self):
        db = FakeDB()
        db.keys["Pages"] = "Id"
        db.scan_pages["Pages"] = [
            ([
                {"Id": "p1", "description": None, "native_description": "Опис1"},
                {"Id": "p2", "description": "already translated", "native_description": "Опис2"},
            ], True),
            ([
                {"Id": "p3", "description": "", "native_description": "Опис3"},
            ], False),
        ]
        updater = make_updater(db)
        translations = updater._collect_translations()
        self.assertEqual(
            {t["Id"]: t["native_description"] for t in translations},
            {"p1": "Опис1", "p3": "Опис3"},
        )


class TestStartTranslation(unittest.TestCase):
    def test_starts_when_translations_pending(self):
        calls = []
        runtime = SimpleNamespace(
            database=FakeDB(),
            start_translation=lambda task_name, items: calls.append((task_name, items)),
        )
        updater = DatabaseUpdater(runtime=runtime)
        updater._collect_translations = lambda: [{"Id": "p1", "native_description": "X"}]

        updater.start_translation()

        self.assertEqual(len(calls), 1)
        task_name, items = calls[0]
        self.assertTrue(task_name.startswith("DBT_"))
        self.assertEqual(items, ["X"])

    def test_noop_when_nothing_pending(self):
        calls = []
        runtime = SimpleNamespace(
            database=FakeDB(),
            start_translation=lambda **kw: calls.append(kw),
        )
        updater = DatabaseUpdater(runtime=runtime)
        updater._collect_translations = lambda: []

        updater.start_translation()
        self.assertEqual(calls, [])


class TestCompleteTranslation(unittest.TestCase):
    def setUp(self):
        self.db = FakeDB()
        self.db.keys["Pages"] = "Id"
        self.updater = make_updater(self.db)

    def test_applies_translation_and_invalidates_linked_documents(self):
        self.updater._collect_translations = lambda: [
            {"Id": "p1", "native_description": "Опис1"},
            {"Id": "p2", "native_description": "Опис2"},  # no translation available
        ]
        self.db.links[("Pages", "doc_links", "p1")] = {"d1"}
        self.db.records["Documents"] = {"d1": {"url": "https://x/1"}}

        self.updater.complete_translation("task1", {"Опис1": "Translated 1"})

        pages_write = [c for c in self.db.write_calls if c[0] == "Pages"][0]
        self.assertEqual(len(pages_write[1]), 1)
        self.assertEqual(pages_write[1][0]["description"], "Translated 1")

        # bookkeeping write: update-only, so a deleted doc can't be recreated
        self.assertEqual([c for c in self.db.write_calls if c[0] == "Documents"], [])
        docs_write = [c for c in self.db.update_calls if c[0] == "Documents"][0]
        self.assertEqual(docs_write[1], [{"url": "https://x/1", "lookup_status": "invalid"}])

    def test_no_matching_translation_writes_nothing(self):
        self.updater._collect_translations = lambda: [
            {"Id": "p1", "native_description": "Опис1"},
        ]
        self.updater.complete_translation("task1", {"Something else": "X"})
        self.assertEqual(self.db.write_calls, [])


# ---------------------------------------------------------------------------
# DatabaseUpdateManager
# ---------------------------------------------------------------------------

class TestBatchSplitting(unittest.TestCase):
    def setUp(self):
        self.manager = make_manager()
        self.recorded = []
        self.manager._create_task = lambda *args, **kw: self.recorded.append((args, kw))

    def test_start_document_update_rejects_non_string_elements(self):
        with self.assertRaises(ValueError):
            self.manager.start_document_update([1, 2, 3])

    def test_start_document_update_empty_returns_none(self):
        self.assertIsNone(self.manager.start_document_update([]))
        self.assertEqual(self.recorded, [])

    def test_start_document_update_batches_by_batch_size(self):
        urls = [f"https://x/{i}" for i in range(45)]
        task_name = self.manager.start_document_update(urls)

        self.assertTrue(task_name.startswith("DBD_"))
        (name, kind, desc, total, batches, *_), kw = self.recorded[0]
        self.assertEqual(total, 45)
        sizes = [len(b["urls"]) for b in batches]
        self.assertEqual(sizes, [20, 20, 5])
        # WikiDocTracker / BD:Missing Metadata batches have no content-derived
        # provenance -- must explicitly opt out of creation, not just rely on a
        # default (the default exists only to preserve pre-tagging legacy tasks).
        self.assertTrue(all(b.get("allow_create") is False for b in batches))

    def test_start_update_normalizes_titles_and_sets_deep_flag(self):
        self.manager.start_update(["архів:дажо/д "], deep=True)
        (name, kind, desc, total, batches, *_), kw = self.recorded[0]
        self.assertEqual(batches[0]["titles"], [_normalize_title("архів:дажо/д ")])
        self.assertTrue(batches[0]["deep"])

    def test_start_update_drops_db_excluded_titles(self):
        self.manager.start_update(
            ["Архів:Єврейське_містечко/Подільська_губернія", "Архів:ДАХмО/227"], deep=True)
        (name, kind, desc, total, batches, *_), kw = self.recorded[0]
        self.assertEqual(total, 1)
        self.assertEqual(batches[0]["titles"], [_normalize_title("Архів:ДАХмО/227")])

    def test_start_update_all_db_excluded_queues_nothing(self):
        self.assertIsNone(self.manager.start_update(["Архів:Єврейське_містечко"], deep=True))
        self.assertEqual(self.recorded, [])


class TestUpdatePageRecordsDbExcluded(unittest.TestCase):
    def setUp(self):
        self.updater = make_updater()
        self.requested = []

        def fake_get_page_info(titles):
            self.requested.extend(titles)
            return [], []
        self.updater._get_page_info = fake_get_page_info

    def test_all_excluded_returns_false_without_fetching(self):
        result = self.updater.update_page_records(
            ["Архів:Єврейське_містечко", "Архів:Єврейське_містечко/Київська_губернія"])
        self.assertFalse(result)
        self.assertEqual(self.requested, [])

    def test_excluded_titles_filtered_from_mixed_batch(self):
        self.updater.update_page_records(
            ["Архів:Єврейське_містечко/Київська_губернія", "Архів:ДАКО/1/325"])
        self.assertEqual(self.requested, ["Архів:ДАКО/1/325"])


class TestUpdatePageRecordsRedlinkedChildren(unittest.TestCase):
    """A parent page's red-linked children (no wiki page yet) stay linked to it
    when a record exists for them, e.g. one the spreadsheet importer made."""

    PARENT = "Архів:ДАЧкО/Р"
    LIVE = "Архів:ДАЧкО/Р-53"
    RED = "Архів:ДАЧкО/Р-106"
    RED_NO_RECORD = "Архів:ДАЧкО/Р-999"
    GONE = "Архів:ДАЧкО/Р-7"

    def setUp(self):
        self.db = FakeDB()
        ids = {self.PARENT: "p", self.LIVE: "c_live", self.RED: "c_red", self.GONE: "c_gone"}
        self.db.lookup_map["Pages"] = {page_url_from_title(_normalize_title(t)): i for t, i in ids.items()}
        self.db.records["Pages"] = {
            i: {"Id": i, **_form_simple_page_record(t)} for t, i in ids.items()}
        self.db.links[("Pages", "children", "p")] = {"c_live", "c_red", "c_gone"}
        self.updater = make_updater(self.db)
        info = {
            "title": _normalize_title(self.PARENT),
            "record": _form_simple_page_record(self.PARENT),
            "links": {
                "parent": None,
                "children": [
                    {"title": self.LIVE, "exists": True},
                    {"title": self.RED, "exists": False},
                    {"title": self.RED_NO_RECORD, "exists": False},
                ],
                "internal_links": [], "commons_links": [], "interwiki_links": [],
                "external_links": [],
            },
        }
        self.updater._get_page_info = lambda titles: ([info], [])

    def test_redlinked_child_with_record_stays_linked(self):
        self.updater.update_page_records([self.PARENT], update_doc_metadata=False)
        self.assertEqual(self.db.links[("Pages", "children", "p")], {"c_live", "c_red"})

    def test_redlinked_child_without_record_is_not_created(self):
        self.updater.update_page_records([self.PARENT], update_doc_metadata=False)
        written = [rec.get("title") for _, recs in self.db.write_calls for rec in
                   (recs if isinstance(recs, list) else [recs])]
        self.assertNotIn(_normalize_title(self.RED_NO_RECORD), written)
        self.assertNotIn(_normalize_title(self.RED), written)


class TestUpdatePageRecordsDropsAllDocLinks(unittest.TestCase):
    """A page whose wiki text no longer links any document loses its doc links
    (unless the orphan guard keeps a curated one)."""

    PAGE = "Архів:ДАЧкО"

    def _run(self, doc_fields):
        db = FakeDB()
        page_url = page_url_from_title(_normalize_title(self.PAGE))
        db.lookup_map["Pages"] = {page_url: "p"}
        db.records["Pages"] = {"p": {"Id": "p", **_form_simple_page_record(self.PAGE)}}
        db.records["Documents"] = {"d": {"Id": "d", "url": "https://ck.archives.gov.ua/",
                                         "owning_pages": [{"Id": "p"}], **doc_fields}}
        db.links[("Pages", "doc_links", "p")] = {"d"}
        updater = make_updater(db)
        info = {"title": _normalize_title(self.PAGE), "record": _form_simple_page_record(self.PAGE),
                "links": {"parent": None, "children": [], "internal_links": [], "commons_links": [],
                          "interwiki_links": [], "external_links": ["https://ck.archives.gov.ua/"]}}
        updater._get_page_info = lambda titles: ([info], [])
        updater.update_page_records([self.PAGE], update_doc_metadata=False)
        return db.links[("Pages", "doc_links", "p")]

    def test_uncurated_link_is_removed(self):
        self.assertEqual(self._run({}), set())

    def test_curated_link_is_kept_by_the_guard(self):
        self.assertEqual(self._run({"last_imported": "2026-11-18"}), {"d"})


class TestSelfLinkCuration(unittest.TestCase):
    """Curated values on a self-link record (doc url == its page url) move to the
    page's one real document; the self-link record itself is left in place."""

    PAGE = "Архів:ДАЧкО/8/1/33"
    PAGE_URL = "https://uk.wikisource.org/wiki/Архів:ДАЧкО/8/1/33"
    FILE = "https://commons.wikimedia.org/wiki/File:DACHKO_8-1-33_test.pdf"
    FILE2 = "https://commons.wikimedia.org/wiki/File:DACHKO_8-1-33_test_2.pdf"

    def _db(self, extra=None):
        db = FakeDB()
        db.records["Documents"] = {
            "s": {"Id": "s", "url": self.PAGE_URL, "label": "DACHKO/8/1/33", "process_code": "save",
                  "OLD_process_code": "P2", "doc_type": ["Legal & Land"], "comments": "team note",
                  "last_imported": "2026-11-19", "filename": "DACHKO-8-1-33", "import_message": None},
            "r": {"Id": "r", "url": self.FILE, "label": "DACHKO/8/1/33", "process_code": "new",
                  "filename": "DACHKO-8-1-33", "import_message": None},
            **(extra or {}),
        }
        return db

    def _updates(self, db):
        return {u["url"]: u for _, recs in db.update_calls for u in recs}

    def test_copies_onto_the_one_candidate(self):
        db = self._db()
        changed = make_updater(db)._propagate_kept_doc_curation(
            {"p": (_normalize_title(self.PAGE), {"r"}, {"s"})})
        self.assertTrue(changed)
        upd = self._updates(db)
        self.assertEqual(upd[self.FILE]["process_code"], "save")
        self.assertEqual(upd[self.FILE]["OLD_process_code"], "P2")
        self.assertEqual(upd[self.FILE]["doc_type"], ["Legal & Land"])
        self.assertEqual(upd[self.FILE]["comments"], "team note")
        self.assertNotIn("filename", upd[self.FILE])   # same value already
        self.assertIn("copied from self-link record", upd[self.FILE]["import_message"])
        self.assertIn("copied to " + self.FILE, upd[self.PAGE_URL]["import_message"])
        self.assertEqual(set(upd[self.PAGE_URL]), {"url", "import_message"})

    def test_two_candidates_copy_nothing_and_note_once(self):
        db = self._db({"r2": {"Id": "r2", "url": self.FILE2, "process_code": "new"}})
        updater = make_updater(db)
        updater._propagate_kept_doc_curation({"p": (_normalize_title(self.PAGE), {"r", "r2"}, {"s"})})
        upd = self._updates(db)
        self.assertEqual(set(upd), {self.PAGE_URL})
        self.assertIn("2 candidate documents", upd[self.PAGE_URL]["import_message"])
        db.records["Documents"]["s"]["import_message"] = upd[self.PAGE_URL]["import_message"]
        db.update_calls.clear()
        self.assertFalse(updater._propagate_kept_doc_curation(
            {"p": (_normalize_title(self.PAGE), {"r", "r2"}, {"s"})}))

    def test_self_link_with_page_fields_only_is_ignored(self):
        db = self._db()
        for f in ("process_code", "OLD_process_code", "doc_type"):
            db.records["Documents"]["s"][f] = None
        self.assertFalse(make_updater(db)._propagate_kept_doc_curation(
            {"p": (_normalize_title(self.PAGE), {"r"}, {"s"})}))

    def test_second_run_is_a_no_op(self):
        db = self._db()
        updater = make_updater(db)
        pages = {"p": (_normalize_title(self.PAGE), {"r"}, {"s"})}
        updater._propagate_kept_doc_curation(pages)
        for url, u in self._updates(db).items():
            rid = "r" if url == self.FILE else "s"
            db.records["Documents"][rid].update(u)
        db.update_calls.clear()
        self.assertFalse(updater._propagate_kept_doc_curation(pages))

    def _kept(self, url, extra=None):
        db = self._db(extra)
        db.records["Documents"]["s"]["url"] = url
        return db

    def test_broken_link_record_is_copied(self):
        db = self._kept("http://k/")
        make_updater(db)._propagate_kept_doc_curation({"p": (_normalize_title(self.PAGE), {"r"}, {"s"})})
        upd = self._updates(db)
        self.assertEqual(upd[self.FILE]["process_code"], "save")
        self.assertIn("copied from broken link record http://k/", upd[self.FILE]["import_message"])

    def test_upload_link_to_same_file_is_copied(self):
        db = self._kept("https://upload.wikimedia.org/wikipedia/commons/d/d2/DACHKO_8-1-33_test.pdf")
        make_updater(db)._propagate_kept_doc_curation({"p": (_normalize_title(self.PAGE), {"r"}, {"s"})})
        self.assertEqual(self._updates(db)[self.FILE]["process_code"], "save")

    def test_other_file_is_flagged_not_copied(self):
        old = "https://commons.wikimedia.org/wiki/File:DACHKO_8-1-33_older.pdf"
        db = self._kept(old)
        updater = make_updater(db)
        pages = {"p": (_normalize_title(self.PAGE), {"r"}, {"s"})}
        self.assertTrue(updater._propagate_kept_doc_curation(pages))
        upd = self._updates(db)
        self.assertNotIn("process_code", upd[self.FILE])
        self.assertTrue(upd[self.FILE]["anomaly"])
        self.assertIn(old, upd[self.FILE]["anomaly_comment"])
        self.assertIn("flagged for review", upd[old]["import_message"])
        for url, u in upd.items():
            db.records["Documents"]["r" if url == self.FILE else "s"].update(u)
        db.update_calls.clear()
        self.assertFalse(updater._propagate_kept_doc_curation(pages))

    def test_kept_doc_kind(self):
        page = normalize_url(self.PAGE_URL)
        self.assertEqual(_kept_doc_kind(self.PAGE_URL, page, self.FILE), "self-link")
        self.assertEqual(_kept_doc_kind("http://k/", page, self.FILE), "broken link")
        self.assertEqual(_kept_doc_kind(
            "https://upload.wikimedia.org/wikipedia/commons/d/d2/DACHKO_8-1-33_test.pdf", page, self.FILE), "same file")
        self.assertEqual(_kept_doc_kind(
            "https://upload.wikimedia.org/wikipedia/commons/d/d2/other.pdf", page, self.FILE), "other file")
        self.assertEqual(_kept_doc_kind("https://www.familysearch.org/film/1", page, self.FILE), "other file")

    def test_copy_rules(self):
        copy, kept = _self_link_copy(
            {"process_code": "save", "comments": "a", "filename": "X-1", "processor": "jb"},
            {"process_code": "check", "comments": "", "filename": "X-1-default", "label": "X/1", "processor": "jb"})
        self.assertEqual(copy, {"comments": "a"})
        self.assertEqual(kept, ["process_code", "filename"])
        copy, _ = _self_link_copy({"filename": "custom"}, {"filename": "X-1", "label": "X/1"})
        self.assertEqual(copy, {"filename": "custom"})


class TestDbExcluded(unittest.TestCase):
    def test_root_and_subpages_excluded(self):
        self.assertTrue(db_excluded("Архів:Єврейське_містечко"))
        self.assertTrue(db_excluded("Архів:Єврейське містечко/Подільська губернія"))

    def test_other_titles_not_excluded(self):
        self.assertFalse(db_excluded("Архів:ДАХмО/227/2д/370"))
        # prefix match needs a "/" boundary
        self.assertFalse(db_excluded("Архів:Єврейське_містечко_2"))


class TestExecuteSubtaskDispatch(unittest.TestCase):
    def setUp(self):
        self.manager = make_manager()

    def test_dispatches_page_update(self):
        calls = []
        self.manager._execute_page_update_subtask = lambda st: calls.append(("page", st))
        self.manager._execute_doc_update_subtask = lambda st: calls.append(("doc", st))
        subtask = {"payload": {"kind": DatabaseUpdateManager._PAGE_UPDATE_KIND}}
        self.manager.execute_subtask(subtask)
        self.assertEqual(calls, [("page", subtask)])

    def test_dispatches_doc_update(self):
        calls = []
        self.manager._execute_page_update_subtask = lambda st: calls.append(("page", st))
        self.manager._execute_doc_update_subtask = lambda st: calls.append(("doc", st))
        subtask = {"payload": {"kind": DatabaseUpdateManager._DOC_UPDATE_KIND}}
        self.manager.execute_subtask(subtask)
        self.assertEqual(calls, [("doc", subtask)])

    def test_unknown_kind_raises(self):
        with self.assertRaises(ValueError):
            self.manager.execute_subtask({"payload": {"kind": "nonsense"}})


class TestExecutePageUpdateSubtask(unittest.TestCase):
    def setUp(self):
        self.manager = make_manager()
        self.progress_calls = []
        self.manager._update_progress = lambda tid, inc: self.progress_calls.append((tid, inc))
        self.manager._update_doc_metadata = lambda titles, **kw: None
        self.manager._start_child_page_update_task = lambda titles, **kw: None

    def test_success_path_records_updated_result(self):
        self.manager._updater = SimpleNamespace(
            update_page_records=lambda titles, update_doc_metadata: True
        )
        subtask = {
            "task_id": "t1",
            "index": 0,
            "payload": {"kind": "update_pages", "titles": ["A", "B"], "deep": False},
        }
        self.manager._execute_page_update_subtask(subtask)

        self.assertEqual(subtask["payload"]["updated"], True)
        self.assertEqual(subtask["payload"]["titles"], ["A", "B"])
        self.assertNotIn("error", subtask["payload"])
        self.assertEqual(self.progress_calls, [("t1", 2)])

    def test_failure_path_propagates_and_skips_followups(self):
        # regression test: update_page_records failing must propagate out of
        # execute_subtask so TaskManager's own retry logic (bounded by
        # _max_attempts) sees it and releases the subtask for a retry, instead
        # of it being logged and silently marked "completed" -- which is how
        # an interrupted batch previously left newly-created Document rows
        # permanently unlinked with no automatic retry.
        def boom(titles, update_doc_metadata):
            raise RuntimeError("network exploded")

        self.manager._updater = SimpleNamespace(update_page_records=boom)
        followup_calls = []
        self.manager._update_doc_metadata = lambda titles, **kw: followup_calls.append(titles)

        subtask = {"task_id": "t1", "index": 0, "payload": {"kind": "update_pages", "titles": ["A"]}}
        with self.assertRaises(RuntimeError):
            self.manager._execute_page_update_subtask(subtask)

        self.assertEqual(followup_calls, [])  # skipped since update_page_records failed
        self.assertEqual(self.progress_calls, [])  # progress not recorded for a failed attempt

    def test_deep_batch_triggers_child_page_task(self):
        self.manager._updater = SimpleNamespace(
            update_page_records=lambda titles, update_doc_metadata: True
        )
        child_calls = []
        self.manager._start_child_page_update_task = lambda titles, **kw: child_calls.append(titles)

        subtask = {"task_id": "t1", "index": 0, "payload": {"kind": "update_pages", "titles": ["A"], "deep": True}}
        self.manager._execute_page_update_subtask(subtask)

        self.assertEqual(child_calls, [["A"]])


class TestExecuteDocUpdateSubtask(unittest.TestCase):
    def setUp(self):
        self.manager = make_manager()
        self.progress_calls = []
        self.manager._update_progress = lambda tid, inc: self.progress_calls.append((tid, inc))

    def test_success_path(self):
        self.manager._updater = SimpleNamespace(
            update_doc_records=lambda urls, update_doc_metadata, allow_create=False: True
        )
        subtask = {"task_id": "t1", "index": 0, "payload": {"kind": "update_docs", "urls": ["u1", "u2"]}}
        self.manager._execute_doc_update_subtask(subtask)

        self.assertEqual(subtask["payload"]["updated"], True)
        self.assertNotIn("error", subtask["payload"])
        self.assertEqual(self.progress_calls, [("t1", 2)])

    def test_failure_path_propagates(self):
        # regression test: same reasoning as page-update subtasks -- a failure
        # here must propagate so TaskManager retries the subtask instead of
        # silently marking a failed batch "completed".
        def boom(urls, update_doc_metadata, allow_create=False):
            raise RuntimeError("timeout")

        self.manager._updater = SimpleNamespace(update_doc_records=boom)
        subtask = {"task_id": "t1", "index": 0, "payload": {"kind": "update_docs", "urls": ["u1"]}}
        with self.assertRaises(RuntimeError):
            self.manager._execute_doc_update_subtask(subtask)

        self.assertEqual(self.progress_calls, [])  # progress not recorded for a failed attempt

    def test_allow_create_defaults_true_for_legacy_payload_missing_the_key(self):
        # a task queued before allow_create tagging existed has no such key in
        # its payload -- it must keep the behavior it was created under
        # (creation was unconditionally allowed, there was no guard yet), not
        # be silently reinterpreted as newly-restricted on resume.
        recorded = []
        self.manager._updater = SimpleNamespace(
            update_doc_records=lambda urls, update_doc_metadata, allow_create=False:
                recorded.append(allow_create)
        )
        subtask = {"task_id": "t1", "index": 0, "payload": {"kind": "update_docs", "urls": ["u1"]}}
        self.manager._execute_doc_update_subtask(subtask)

        self.assertEqual(recorded, [True])

    def test_allow_create_true_is_forwarded_from_payload(self):
        # _update_doc_metadata's deferred/batched path tags "allow_create": True --
        # a resumed/stale batch must still be able to recreate a missing doc.
        recorded = []
        self.manager._updater = SimpleNamespace(
            update_doc_records=lambda urls, update_doc_metadata, allow_create=False:
                recorded.append(allow_create)
        )
        subtask = {"task_id": "t1", "index": 0, "payload": {"kind": "update_docs", "urls": ["u1"], "allow_create": True}}
        self.manager._execute_doc_update_subtask(subtask)

        self.assertEqual(recorded, [True])

    def test_allow_create_false_is_forwarded_from_payload(self):
        # start_document_update's batches (WikiDocTracker / BD:Missing Metadata)
        # tag "allow_create": False explicitly -- must be honored, not overridden
        # by the legacy-payload default.
        recorded = []
        self.manager._updater = SimpleNamespace(
            update_doc_records=lambda urls, update_doc_metadata, allow_create=False:
                recorded.append(allow_create)
        )
        subtask = {"task_id": "t1", "index": 0, "payload": {"kind": "update_docs", "urls": ["u1"], "allow_create": False}}
        self.manager._execute_doc_update_subtask(subtask)

        self.assertEqual(recorded, [False])


class TestUpdateDocMetadataHelper(unittest.TestCase):
    def setUp(self):
        self.db = FakeDB()
        self.manager = make_manager()

    def test_small_doc_set_batched_directly(self):
        page_url = _page_urls_from_titles("Архів:ДАЖО/Д")
        self.db.lookup_map["Pages"] = {page_url: "p1"}
        self.db.links[("Pages", "doc_links", "p1")] = {"d1"}
        self.db.records["Documents"] = {"d1": {"url": "https://x/1"}}

        recorded = []
        self.manager._updater = SimpleNamespace(
            _db=self.db,
            update_doc_records=lambda urls, update_doc_metadata, allow_create=False:
                recorded.append((urls, allow_create)),
        )

        self.manager._update_doc_metadata(["Архів:ДАЖО/Д"])
        # allow_create=True: these urls are content-derived (Pages.doc_links, just
        # populated by update_page_records), not from WikiDocTracker or the
        # BD:Missing Metadata backfill -- a resumed/stale batch must still be able
        # to recreate a doc that no longer exists.
        self.assertEqual(recorded, [(["https://x/1"], True)])

    def test_large_doc_set_creates_batched_task_instead(self):
        page_url = _page_urls_from_titles("Архів:ДАЖО/Д")
        self.db.lookup_map["Pages"] = {page_url: "p1"}
        doc_ids = {f"d{i}" for i in range(10)}
        self.db.links[("Pages", "doc_links", "p1")] = doc_ids
        self.db.records["Documents"] = {did: {"url": f"https://x/{did}"} for did in doc_ids}

        created_tasks = []
        self.manager._create_task = lambda *args, **kw: created_tasks.append((args, kw))
        recorded = []
        self.manager._updater = SimpleNamespace(
            _db=self.db,
            update_doc_records=lambda urls, update_doc_metadata, allow_create=False:
                recorded.append((urls, allow_create)),
        )

        self.manager._update_doc_metadata(["Архів:ДАЖО/Д"])

        self.assertEqual(recorded, [])  # not handled inline
        self.assertEqual(len(created_tasks), 1)
        (task_name, kind, title, total, batches, *_rest), _kw = created_tasks[0]
        self.assertTrue(all(b.get("allow_create") is True for b in batches))

    def test_lookup_error_for_one_title_does_not_abort_others(self):
        page_url = _page_urls_from_titles("Архів:ДАЖО/Д")
        self.db.lookup_map["Pages"] = {page_url: "p1"}
        self.db.links[("Pages", "doc_links", "p1")] = {"d1"}
        self.db.records["Documents"] = {"d1": {"url": "https://x/1"}}

        recorded = []
        self.manager._updater = SimpleNamespace(
            _db=self.db,
            update_doc_records=lambda urls, update_doc_metadata, allow_create=False:
                recorded.append((urls, allow_create)),
        )

        self.manager._update_doc_metadata(["Архів:Unknown/Title", "Архів:ДАЖО/Д"])
        self.assertEqual(recorded, [(["https://x/1"], True)])


class TestUpdateProgress(unittest.TestCase):
    def setUp(self):
        self.manager = make_manager()

    def test_increments_completed_count(self):
        self.manager._state_store.insert(
            "db_update", "taskA", '{"completed": 5, "total": 10}'
        )
        self.manager.lookup_task = lambda task_id: {"name": "taskA"}

        self.manager._update_progress("t1", 3)

        import json
        state = json.loads(self.manager._state_store.get("db_update", "taskA"))
        self.assertEqual(state["completed"], 8)

    def test_missing_task_is_silently_ignored(self):
        def raise_key_error(task_id):
            raise KeyError(task_id)

        self.manager.lookup_task = raise_key_error
        # must not raise
        self.manager._update_progress("gone", 1)


class TestCompleteTaskAndStatus(unittest.TestCase):
    def setUp(self):
        self.manager = make_manager()

    def test_complete_task_removes_state(self):
        self.manager._state_store.insert("db_update", "taskA", '{"completed": 1}')
        self.manager.complete_task({"task_id": "t1", "name": "taskA"}, [])
        with self.assertRaises(KeyError):
            self.manager._state_store.get("db_update", "taskA")

    def test_complete_task_missing_state_does_not_raise(self):
        self.manager.complete_task({"task_id": "t1", "name": "unknown"}, [])

    def test_status_parses_all_entries(self):
        self.manager._state_store.insert("db_update", "taskA", '{"completed": 1}')
        self.manager._state_store.insert("db_update", "taskB", '{"completed": 2}')
        result = self.manager.status()
        self.assertEqual(result, {"taskA": {"completed": 1}, "taskB": {"completed": 2}})


class TestChainedLocationUpdate(unittest.TestCase):
    def setUp(self):
        self.manager = make_manager()
        self.location_manager = MagicMock()
        self.location_manager.start_location_update.return_value = "LOC_1"
        self.manager._location_manager = self.location_manager

    @staticmethod
    def subtask(status, urls, update_locations=True):
        return {"status": status, "payload": {
            "kind": "update_docs", "urls": urls, "update_locations": update_locations}}

    def test_start_document_update_tags_batches(self):
        captured = {}
        self.manager._create_task = lambda name, kind, desc, total, batches, deep=False: captured.update(batches=batches)
        self.manager.start_document_update(["u1", "u2"], update_locations=True)
        self.assertTrue(all(b["update_locations"] for b in captured["batches"]))
        self.manager.start_document_update(["u1"])
        self.assertFalse(captured["batches"][0]["update_locations"])

    def test_update_locations_requires_location_manager(self):
        self.manager._location_manager = None
        with self.assertRaises(ValueError):
            self.manager.start_document_update(["u1"], update_locations=True)

    def test_completion_starts_location_update_for_completed_batches(self):
        self.manager.complete_task({"task_id": "t1", "name": "DBD_x"}, [
            self.subtask("completed", ["u1", "u2"]),
            self.subtask("failed", ["u3"]),
            self.subtask("completed", ["u4"]),
        ])
        self.location_manager.start_location_update.assert_called_once_with(["u1", "u2", "u4"])

    def test_completion_without_flag_or_when_cancelled_starts_nothing(self):
        self.manager.complete_task({"task_id": "t1", "name": "DBD_x"},
                                   [self.subtask("completed", ["u1"], update_locations=False)])
        self.manager.complete_task({"task_id": "t2", "name": "DBD_y"},
                                   [self.subtask("completed", ["u1"])], is_cancelled=True)
        self.location_manager.start_location_update.assert_not_called()

    def test_start_update_tags_page_batches(self):
        captured = {}
        self.manager._create_task = lambda name, kind, desc, total, batches, deep=False: captured.update(batches=batches)
        self.manager.start_update(["A", "B"], deep=True, update_locations=True)
        self.assertTrue(all(b["update_locations"] for b in captured["batches"]))

    def test_start_update_requires_location_manager(self):
        self.manager._location_manager = None
        with self.assertRaises(ValueError):
            self.manager.start_update(["A"], update_locations=True)

    def run_page_subtask(self, update_locations, deep=False):
        calls = {}
        self.manager._updater = SimpleNamespace(update_page_records=lambda titles, update_doc_metadata: True)
        self.manager._update_progress = lambda tid, inc: None
        self.manager._update_doc_metadata = lambda titles, **kw: calls.update(metadata=kw)
        self.manager._start_child_page_update_task = lambda titles, **kw: calls.update(children=kw)
        sub = {"task_id": "t1", "index": 0, "payload": {
            "kind": "update_pages", "titles": ["A"], "deep": deep, "update_locations": update_locations}}
        self.manager.execute_subtask(sub)
        return calls, sub

    def test_page_subtask_passes_flag_to_docs_and_children(self):
        calls, sub = self.run_page_subtask(True, deep=True)
        self.assertEqual(calls["metadata"], {"update_locations": True})
        self.assertEqual(calls["children"], {"update_locations": True})
        self.assertTrue(sub["payload"]["update_locations"])

    def test_inline_doc_refresh_starts_location_update(self):
        self.manager._updater = SimpleNamespace(_db=None, update_doc_records=lambda urls, update_doc_metadata, allow_create=False: True)
        with patch("birddog.database_updater._get_linked_doc_urls_by_title", return_value={"A": ["u1", "u2"]}):
            self.manager._update_doc_metadata(["A"], update_locations=True)
        self.location_manager.start_location_update.assert_called_once_with(["u1", "u2"])

    def test_inline_doc_refresh_failure_skips_location_update(self):
        def fail(urls, update_doc_metadata, allow_create=False):
            raise RuntimeError("boom")
        self.manager._updater = SimpleNamespace(_db=None, update_doc_records=fail)
        with patch("birddog.database_updater._get_linked_doc_urls_by_title", return_value={"A": ["u1"]}):
            self.manager._update_doc_metadata(["A"], update_locations=True)
        self.location_manager.start_location_update.assert_not_called()

    def test_deferred_doc_batches_carry_flag(self):
        created = []
        self.manager._create_task = lambda name, kind, desc, total, batches, deep=False: created.append(batches)
        self.manager._updater = SimpleNamespace(_db=None, update_doc_records=lambda urls, update_doc_metadata, allow_create=False: True)
        urls = [f"u{i}" for i in range(10)]  # over _BATCHED_DOC_UPDATE_THRESHOLD
        with patch("birddog.database_updater._get_linked_doc_urls_by_title", return_value={"A": urls}):
            self.manager._update_doc_metadata(["A"], update_locations=True)
        self.assertTrue(all(b["update_locations"] for b in created[0]))
        self.location_manager.start_location_update.assert_not_called()  # chained on completion instead

    def test_doc_update_subtask_carries_flag_to_result(self):
        self.manager._updater = MagicMock()
        self.manager._updater.update_doc_records.return_value = 1
        self.manager._update_progress = lambda task_id, n: None
        sub = {"task_id": "t1", "index": 0, "payload": {
            "kind": "update_docs", "urls": ["u1"], "allow_create": False, "update_locations": True}}
        self.manager.execute_subtask(sub)
        self.assertTrue(sub["payload"]["update_locations"])


class TestCancel(unittest.TestCase):
    def setUp(self):
        self.manager = make_manager()

    def test_cancels_matching_active_task(self):
        self.manager._state_store.insert("db_update", "taskA", '{"completed": 0}')
        self.manager.active_tasks = lambda: [{"name": "taskA", "task_id": "t1"}]

        with patch.object(TaskManager, "cancel") as mock_cancel:
            self.manager.cancel("taskA")

        # patch.object replaces the class attribute with a plain Mock, which
        # (unlike a real function) isn't a descriptor, so super().cancel(...)
        # does not get self auto-bound
        mock_cancel.assert_called_once_with("t1")
        with self.assertRaises(KeyError):
            self.manager._state_store.get("db_update", "taskA")

    def test_no_matching_task_still_clears_state(self):
        self.manager._state_store.insert("db_update", "taskA", '{"completed": 0}')
        self.manager.active_tasks = lambda: []

        with patch.object(TaskManager, "cancel") as mock_cancel:
            self.manager.cancel("taskA")

        mock_cancel.assert_not_called()


class TestUpdateDocumentMetadataManager(unittest.TestCase):
    def setUp(self):
        self.manager = make_manager()

    def test_starts_update_when_docs_missing_metadata(self):
        self.manager._updater = SimpleNamespace(
            get_docs_with_missing_metadata=lambda limit: ["https://x/1"]
        )
        recorded = []
        self.manager.start_document_update = lambda urls: recorded.append(urls)

        self.manager.update_document_metadata()
        self.assertEqual(recorded, [["https://x/1"]])

    def test_noop_when_nothing_missing(self):
        self.manager._updater = SimpleNamespace(get_docs_with_missing_metadata=lambda limit: [])
        recorded = []
        self.manager.start_document_update = lambda urls: recorded.append(urls)

        self.manager.update_document_metadata()
        self.assertEqual(recorded, [])


if __name__ == "__main__":
    unittest.main()
