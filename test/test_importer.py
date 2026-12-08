import datetime
import unittest
from unittest import mock

from birddog.abstract_database import FailedIO

from birddog.database_importer import (
    add_case_page,
    add_page,
    canonical_wiki_url,
    check_redlink,
    check_colour,
    commons_file_url_from_upload,
    date_cell_as_typed,
    excel_display_text,
    get_filename_cell_value,
    merge_descriptions,
    doc_link_availability,
    get_doc_links,
    get_language,
    get_url_and_parent_title,
    is_totals_row,
    page_url_for_file_only_row,
    is_url_redlinked,
    link_pages_to_docs,
    title_from_transliterated_link,
    when_transcribed_as_text,
    map_old_doc_type,
    map_old_process_code,
    new_codes_from_old,
)


class TestMapOldDocType(unittest.TestCase):
    def test_direct_mappings(self):
        self.assertEqual(map_old_doc_type("V"), ["Vitals"])
        self.assertEqual(map_old_doc_type("P"), ["Residence & Identity"])
        self.assertEqual(map_old_doc_type("O"), ["Other"])

    def test_obsolete_m_is_vitals(self):
        self.assertEqual(map_old_doc_type("M"), ["Vitals"])

    def test_c_and_l_are_blank(self):
        self.assertEqual(map_old_doc_type("C"), [])
        self.assertEqual(map_old_doc_type("L"), [])

    def test_unrecognized_and_empty_are_blank(self):
        self.assertEqual(map_old_doc_type("X"), [])
        self.assertEqual(map_old_doc_type(""), [])
        self.assertEqual(map_old_doc_type(None), [])

    def test_multiple_codes(self):
        self.assertEqual(map_old_doc_type("V/C/P"), ["Vitals", "Residence & Identity"])
        self.assertEqual(map_old_doc_type(["O", "L"]), ["Other"])
        self.assertEqual(map_old_doc_type("V, M"), ["Vitals"])

    def test_case_and_whitespace(self):
        self.assertEqual(map_old_doc_type(" v\t"), ["Vitals"])


class TestMapOldProcessCode(unittest.TestCase):
    def test_mappings(self):
        self.assertEqual(map_old_process_code("C1"), "check")
        self.assertEqual(map_old_process_code("C2"), "postpone")
        self.assertEqual(map_old_process_code("P1"), "save")
        self.assertEqual(map_old_process_code("P2"), "save")
        self.assertEqual(map_old_process_code("DP"), "duplicate")
        self.assertEqual(map_old_process_code("NO"), "reject")
        self.assertEqual(map_old_process_code("C3"), "save")
        self.assertEqual(map_old_process_code("FX"), "defer")

    def test_blank_codes(self):
        for code in ("E", "ZZ", "", None):
            self.assertIsNone(map_old_process_code(code), code)

    def test_case_and_whitespace(self):
        self.assertEqual(map_old_process_code(" p1\t"), "save")


class TestNewCodesFromOld(unittest.TestCase):
    def test_both_mapped(self):
        payload = {"OLD_doc_type": "V", "OLD_process_code": "DP"}
        self.assertEqual(new_codes_from_old(payload),
                         {"doc_type": ["Vitals"], "process_code": "duplicate", "index_process_type": None})

    def test_blank_results_clear_new_fields(self):
        payload = {"OLD_doc_type": "C", "OLD_process_code": "E"}
        self.assertEqual(new_codes_from_old(payload),
                         {"doc_type": None, "process_code": None, "index_process_type": None})

    def test_c3_is_save_with_anomaly(self):
        payload = {"OLD_doc_type": "V", "OLD_process_code": " c3\t"}
        self.assertEqual(new_codes_from_old(payload), {
            "doc_type": ["Vitals"],
            "process_code": "save",
            "index_process_type": None,
            "anomaly": True,
            "anomaly_comment": "formerly C3 process code",
        })

    def test_other_codes_leave_anomaly_alone(self):
        for code in ("P1", "E", None):
            self.assertNotIn("anomaly", new_codes_from_old({"OLD_process_code": code}), code)

    def test_empty_old_values_clear_new_fields(self):
        payload = {"OLD_doc_type": None, "OLD_process_code": None}
        self.assertEqual(new_codes_from_old(payload),
                         {"doc_type": None, "process_code": None, "index_process_type": None})

    def test_save_with_when_transcribed_is_externally_indexed(self):
        for code in ("P1", "P2", "C3"):
            payload = {"OLD_process_code": code, "when_transcribed": "2019"}
            self.assertEqual(new_codes_from_old(payload)["index_process_type"], "externally_indexed", code)

    def test_save_without_when_transcribed_leaves_index_process_type_blank(self):
        for transcribed in (None, "", "  "):
            payload = {"OLD_process_code": "P1", "when_transcribed": transcribed}
            self.assertIsNone(new_codes_from_old(payload)["index_process_type"], transcribed)
        self.assertIsNone(new_codes_from_old({"OLD_process_code": "P1"})["index_process_type"])

    def test_when_transcribed_only_counts_for_save(self):
        for code in ("C1", "DP", "NO", "FX", "E", None):
            payload = {"OLD_process_code": code, "when_transcribed": "2019"}
            self.assertIsNone(new_codes_from_old(payload)["index_process_type"], code)

    def test_missing_old_fields(self):
        self.assertEqual(new_codes_from_old({"url": "https://x"}), {})


_RED = "action=edit&redlink=1"
_WS = "https://uk.wikisource.org"
_FILE = "https://commons.wikimedia.org/wiki/File:DACHKO_R-5899-12-45_test_(1935).pdf"
_CASE = f"{_WS}/wiki/Архів:ДАЧкО/Р-5899/12/45"


class _Hyperlink:
    def __init__(self, target):
        self.target = target


class _Cell:
    def __init__(self, link=None, value=None):
        self.hyperlink = _Hyperlink(link) if link else None
        self.value = value


class _Sheet:
    title = "DACHKO R-5899-12"

    def __init__(self, cells):
        self._cells = cells

    def __getitem__(self, addr):
        return self._cells.get(addr, _Cell())


class TestGetLanguage(unittest.TestCase):
    def _get(self, value):
        return get_language(_Sheet({"O5": _Cell(value=value)}), "O5", "")

    def test_misspelled_ukrainian_is_corrected(self):
        self.assertEqual(self._get("English, Ukranian & Hebrew")[0], ["English", "Ukrainian", "Hebrew"])

    def test_correct_spelling_kept(self):
        self.assertEqual(self._get("Ukrainian/Polish")[0], ["Ukrainian", "Polish"])

    def test_russ_abbreviation(self):
        self.assertEqual(self._get("Russ")[0], ["Russian"])

    def test_blank_and_various(self):
        self.assertIsNone(self._get(None)[0])
        self.assertIsNone(self._get("Various")[0])


class TestCanonicalWikiUrlRedlink(unittest.TestCase):
    def test_index_php_redlink_keeps_marker(self):
        url = canonical_wiki_url(f"{_WS}/w/index.php?title=Архів:ДАЧкО/1/1/40&{_RED}")
        self.assertEqual(url, f"{_WS}/wiki/Архів:ДАЧкО/1/1/40?{_RED}")
        self.assertEqual(is_url_redlinked(url), (True, f"{_WS}/wiki/Архів:ДАЧкО/1/1/40"))

    def test_index_php_without_redlink_has_no_query(self):
        url = canonical_wiki_url(f"{_WS}/w/index.php?title=Архів:ДАЧкО/1/1/40")
        self.assertEqual(url, f"{_WS}/wiki/Архів:ДАЧкО/1/1/40")

    def test_wiki_url_is_unchanged(self):
        url = f"{_FILE}?{_RED}"
        self.assertEqual(canonical_wiki_url(url), url)


class TestDocLinkAvailability(unittest.TestCase):
    def test_redlinked_file_is_redlinked_on_a_linked_page(self):
        self.assertEqual(doc_link_availability(f"{_FILE}?{_RED}", _CASE, "linked"), (_FILE, "redlinked"))

    def test_linked_file_inherits_page_availability(self):
        self.assertEqual(doc_link_availability(_FILE, _CASE, "linked"), (_FILE, "linked"))
        self.assertEqual(doc_link_availability(_FILE, _CASE, "unlinked"), (_FILE, "unlinked"))

    def test_linked_file_on_redlinked_page_is_linked(self):
        self.assertEqual(doc_link_availability(_FILE, _CASE, "redlinked"), (_FILE, "linked"))

    def test_self_link_of_redlinked_page_stays_redlinked(self):
        self.assertEqual(doc_link_availability(_CASE, _CASE, "redlinked"), (_CASE, "redlinked"))
        self.assertEqual(doc_link_availability(f"{_CASE}?{_RED}", _CASE, "redlinked"), (_CASE, "redlinked"))


class TestGetDocLinksRedlink(unittest.TestCase):
    def test_redlinked_file_is_not_flagged(self):
        ws = _Sheet({"B51": _Cell(f"{_FILE}?{_RED}", "desc")})
        with self.assertNoLogs("birddog.log", level="WARNING"):
            message, links = get_doc_links(ws, "B51", "", _CASE)
        self.assertEqual(message, "")
        self.assertEqual(links, [f"{_FILE}?{_RED}"])

    def test_non_document_link_is_still_flagged(self):
        ws = _Sheet({"B9": _Cell("http://k/", "desc")})
        with self.assertLogs("birddog.log", level="WARNING"):
            message, links = get_doc_links(ws, "B9", "", _CASE)
        self.assertIn("differs from the page url", message)

    def test_redlinked_self_link_is_not_flagged(self):
        ws = _Sheet({"B7": _Cell(f"{_CASE}?{_RED}", "desc")})
        with self.assertNoLogs("birddog.log", level="WARNING"):
            message, links = get_doc_links(ws, "B7", "", f"{_CASE}?{_RED}")
        self.assertEqual(message, "")


class TestAddPageRedlink(unittest.TestCase):
    def _page(self, url, parent_url):
        return {"title": "t", "url": url, "label": "DACHKO/1/1/40", "parent_url": parent_url,
                "doc_links": [], "comments": ""}

    def test_index_php_redlinked_page_is_redlinked_with_bare_parent(self):
        table = []
        add_page(self._page(
            canonical_wiki_url(f"{_WS}/w/index.php?title=Архів:ДАЧкО/1/1/40&{_RED}"),
            canonical_wiki_url(f"{_WS}/w/index.php?title=Архів:ДАЧкО/1/1&{_RED}")), table)
        self.assertEqual(table[0]["availability"], "redlinked")
        self.assertEqual(table[0]["url"], f"{_WS}/wiki/Архів:ДАЧкО/1/1/40")
        self.assertEqual(table[0]["parent_url"], f"{_WS}/wiki/Архів:ДАЧкО/1/1")

    def test_linked_page_stays_linked(self):
        table = []
        add_page(self._page(f"{_WS}/wiki/Архів:ДАЧкО/1/1/40", f"{_WS}/wiki/Архів:ДАЧкО/1/1"), table)
        self.assertEqual(table[0]["availability"], "linked")
        self.assertEqual(table[0]["parent_url"], f"{_WS}/wiki/Архів:ДАЧкО/1/1")


class TestCheckRedlinkUnlinkedComment(unittest.TestCase):
    """A row commented "unlinked" with no process code is deliberately pageless."""

    def _page(self, comments, process_code=None, url=f"{_CASE}?{_RED}"):
        return {"title": "t", "url": url, "comments": comments, "OLD_process_code": process_code}

    def test_unlinked_comment_overrides_redlink(self):
        page = check_redlink(self._page("unlinked"))
        self.assertEqual(page["availability"], "unlinked")
        self.assertEqual(page["url"], _CASE)

    def test_unlinked_comment_is_case_and_space_insensitive(self):
        self.assertEqual(check_redlink(self._page(" Unlinked "))["availability"], "unlinked")

    def test_process_code_keeps_redlinked(self):
        self.assertEqual(check_redlink(self._page("unlinked", "S"))["availability"], "redlinked")

    def test_unlinked_with_a_reason_counts(self):
        for comment in ("unlinked - unnecessary description file", "unnecessary description file - unlinked",
                        "unlinked, unnecessary description file", "unlinked [JB] assuming Jewish"):
            self.assertEqual(check_redlink(self._page(comment))["availability"], "unlinked", comment)

    def test_comment_merely_mentioning_unlinked_does_not_count(self):
        for comment in ("linked to page with 2 unlinked opuses", "has unlinked siblings"):
            self.assertEqual(check_redlink(self._page(comment))["availability"], "redlinked", comment)

    def test_unlinked_at_the_end_counts(self):
        for comment in ("unnecessary; unlinked", "unnecessary, unlinked.", "unlinked. [JB] assuming non-Jewish"):
            self.assertEqual(check_redlink(self._page(comment))["availability"], "unlinked", comment)

    def test_other_comments_keep_redlinked(self):
        for comment in (None, "", "unnecessary description file", "File link is no good", "relinked later"):
            self.assertEqual(check_redlink(self._page(comment))["availability"], "redlinked", comment)


class _C:
    def __init__(self, value):
        self.value = value


class TestIsTotalsRow(unittest.TestCase):
    def test_formula_text(self):
        self.assertTrue(is_totals_row(_C("=ROWS(A8)"), _C(None)))

    def test_cached_count_with_label(self):
        # data_only=True gives the formula's cached number; the label marks the row
        for label in ("# opuses listed", "# cases listed", " # funds listed"):
            self.assertTrue(is_totals_row(_C(3), _C(label)))

    def test_ordinary_rows(self):
        self.assertFalse(is_totals_row(_C(1.0), _C("Audit tales (1834, 1850)")))
        self.assertFalse(is_totals_row(_C(None), _C(None)))
        self.assertFalse(is_totals_row(_C(2), None))


class TestTitleFromTransliteratedLink(unittest.TestCase):
    URL = f"{_WS}/wiki/Архів:ДАЧкО/Р-5899/1/177а"

    def test_latin_cell_takes_cyrillic_link_title(self):
        self.assertEqual(title_from_transliterated_link("ДАЧкО/Р-5899/1/177a", self.URL), ("ДАЧкО/Р-5899/1/177а", ""))
        self.assertEqual(title_from_transliterated_link("ДАЧкО/Р-5899/1/177a", f"{self.URL}?{_RED}"),
                         ("ДАЧкО/Р-5899/1/177а", ""))
        self.assertEqual(title_from_transliterated_link("ДАЧкО/835/1/13zh", f"{_WS}/wiki/Архів:ДАЧкО/835/1/13ж"),
                         ("ДАЧкО/835/1/13ж", ""))

    def test_alphabet_position_letters_take_link_title_with_a_note(self):
        title, note = title_from_transliterated_link("ДАЧкО/550/2/1c", f"{_WS}/wiki/Архів:ДАЧкО/550/2/1в")
        self.assertEqual(title, "ДАЧкО/550/2/1в")
        self.assertIn("1c taken as 1в", note)

    def test_different_case_number_keeps_cell_title(self):
        self.assertEqual(title_from_transliterated_link("ДАЧкО/Р-5899/1/178a", self.URL), ("ДАЧкО/Р-5899/1/178a", ""))
        self.assertEqual(title_from_transliterated_link("ДАЧкО/Р-5899/1/177", self.URL), ("ДАЧкО/Р-5899/1/177", ""))

    def test_no_link_or_same_title(self):
        self.assertEqual(title_from_transliterated_link("ДАЧкО/1/1/40", ""), ("ДАЧкО/1/1/40", ""))
        self.assertEqual(title_from_transliterated_link("ДАЧкО/Р-5899/1/177а", self.URL), ("ДАЧкО/Р-5899/1/177а", ""))


class TestCommonsFileUrlFromUpload(unittest.TestCase):
    PAGE = "https://commons.wikimedia.org/wiki/File:ДАЧкО_92-1-32_Те_саме_(1914-1916).pdf"

    def test_upload_url(self):
        url = "https://upload.wikimedia.org/wikipedia/commons/d/d2/ДАЧкО_92-1-32_Те_саме_(1914-1916).pdf"
        self.assertEqual(commons_file_url_from_upload(url), self.PAGE)

    def test_thumbnail_and_encoded(self):
        url = ("https://upload.wikimedia.org/wikipedia/commons/thumb/d/d2/"
               "%D0%94%D0%90%D0%A7%D0%BA%D0%9E_92-1-32_%D0%A2%D0%B5_%D1%81%D0%B0%D0%BC%D0%B5_(1914-1916).pdf/"
               "page1-120px-x.jpg")
        self.assertEqual(commons_file_url_from_upload(url), self.PAGE)

    def test_other_urls_unchanged(self):
        for url in ("https://commons.wikimedia.org/wiki/File:X.pdf", "http://k/",
                    "https://upload.wikimedia.org/wikipedia/uk/a/ab/X.pdf"):
            self.assertEqual(commons_file_url_from_upload(url), url)

    def test_get_doc_links_normalizes(self):
        url = "https://upload.wikimedia.org/wikipedia/commons/d/d2/ДАЧкО_92-1-32_Те_саме_(1914-1916).pdf"
        _, links = get_doc_links(_Sheet({"B38": _Cell(url, "desc")}), "B38", "", _CASE)
        self.assertEqual(links, [self.PAGE])


class TestCaseSelfLinkNote(unittest.TestCase):
    def test_case_row_linking_its_page_is_noted(self):
        ws = _Sheet({"B7": _Cell(_CASE, "desc")})
        message, links = get_doc_links(ws, "B7", "", _CASE, note_self_link=True)
        self.assertIn("is the page itself, not a file", message)
        self.assertEqual(links, [_CASE])

    def test_opus_row_self_link_is_not_noted(self):
        ws = _Sheet({"B7": _Cell(_CASE, "desc")})
        with self.assertNoLogs("birddog.log", level="WARNING"):
            message, _ = get_doc_links(ws, "B7", "", _CASE)
        self.assertEqual(message, "")



class TestSheetDescription(unittest.TestCase):
    def _page(self, description):
        return {"title": "ДАЧкО/5", "url": f"{_WS}/wiki/Архів:ДАЧкО/5", "label": "DACHKO/5",
                "description": description, "comments": "", "doc_links": [], "import_message": ""}

    def test_merge_descriptions(self):
        self.assertEqual(merge_descriptions("A", None), "A")
        self.assertEqual(merge_descriptions("A  b", "A b"), "A  b")
        self.assertEqual(merge_descriptions("A", "B"), "A\n[parent list] B")

    def test_sheet_a2_wins_and_old_description_keeps_both(self):
        table = []
        add_page(self._page("Civil registration books of Cherkasy region, Zolotonosha city"), table)
        self.assertEqual(table[0]["OLD_description"],
                         "Civil registration books of Cherkasy region, Zolotonosha city")
        add_page(self._page("Civil registration books, Zolotonosha"), table)
        self.assertEqual(len(table), 1)
        self.assertEqual(table[0]["description"], "Civil registration books, Zolotonosha")
        self.assertEqual(table[0]["OLD_description"],
                         "Civil registration books, Zolotonosha\n"
                         "[parent list] Civil registration books of Cherkasy region, Zolotonosha city")

    def test_same_description_is_not_repeated(self):
        table = []
        add_page(self._page("Uman council"), table)
        add_page(self._page("Uman council"), table)
        self.assertEqual(table[0]["OLD_description"], "Uman council")


class TestCaseRowWithoutFile(unittest.TestCase):
    """A case row with no file link but values in D..O keeps them on a self-link record."""

    def _row(self, **cells):
        from openpyxl import Workbook
        ws = Workbook().active
        ws.title = "DACHKO 9-2"
        ws["A7"] = 5.0
        ws["B7"] = "Book of receipts"
        for addr, value in cells.items():
            ws[f"{addr}7"] = value
        table = []
        add_case_page(False, False, "5", "A7", "A", None, ord("G"), "", "wiki", "9",
                      "DACHKO/9/2/5", "case", "2", "ДАЧкО/9/2", f"{_WS}/wiki/Архів:ДАЧкО/9/2",
                      table, 7, f"{_WS}/w/index.php?title=Архів:ДАЧкО/9/2/5&{_RED}", None,
                      "ДАЧкО/9/2/5", True, ws, None)
        return table[0]

    def test_curated_values_get_a_self_link_record(self):
        page = self._row(D="V", F="C1", I="Gary")
        self.assertEqual(page["doc_links"], [f"{_WS}/wiki/Архів:ДАЧкО/9/2/5?{_RED}"])
        self.assertIn("no file link; curated values kept on a self-link record", page["import_message"])
        self.assertEqual(page["docs_data"][0].get_field("OLD_process_code"), "C1")
        url, availability = doc_link_availability(page["doc_links"][0], page["url"], page["availability"])
        self.assertEqual((url, availability), (page["url"], "redlinked"))

    def test_comment_alone_counts(self):
        self.assertEqual(len(self._row(G="[JB] check later")["doc_links"]), 1)

    def test_row_without_values_has_no_record(self):
        page = self._row()
        self.assertEqual(page["doc_links"], [])
        self.assertNotIn("self-link record", page["import_message"])


class TestExcelDisplayText(unittest.TestCase):
    def test_reads_range_text_when_excel_sheet_is_attached(self):
        from openpyxl import Workbook

        cell = Workbook().active["N8"]
        cell.value = datetime.datetime(2026, 3, 1)
        excel_sheet = mock.Mock()
        excel_sheet.Range.return_value.Text = "March 2026"
        cell.parent._excel_display_worksheet = excel_sheet

        self.assertEqual(excel_display_text(cell), "March 2026")
        excel_sheet.Range.assert_called_once_with("N8")

    def test_import_values_prefer_excel_display_text(self):
        from openpyxl import Workbook

        ws = Workbook().active
        ws["H22"] = datetime.datetime(2016, 1, 2)
        ws["H22"].number_format = "m-d-yy"
        ws["N8"] = datetime.datetime(2026, 3, 1)
        ws["N8"].number_format = "mmm yyyy"
        excel_sheet = mock.Mock()

        def display_for_cell(address):
            cell_range = mock.Mock()
            cell_range.Text = {"H22": "01/02/2016", "N8": "March 2026"}[address]
            return cell_range

        excel_sheet.Range.side_effect = display_for_cell
        ws._excel_display_worksheet = excel_sheet

        self.assertEqual(get_filename_cell_value(ws["H22"]), "01/02/2016")
        self.assertEqual(when_transcribed_as_text(ws["N8"]), "March 2026")

    def test_file_import_context_opens_and_closes_excel(self):
        from types import ModuleType

        from openpyxl import Workbook

        from birddog import database_importer as di

        ws = Workbook().active
        ws["N8"] = datetime.datetime(2026, 3, 1)
        excel_sheet = mock.Mock()
        excel_sheet.Range.return_value.Text = "March 2026"
        excel_workbook = mock.Mock()
        excel_workbook.Worksheets.return_value = excel_sheet
        application = mock.Mock()
        application.Workbooks.Open.return_value = excel_workbook
        client_module = ModuleType("win32com.client")
        client_module.DispatchEx = mock.Mock(return_value=application)
        win32com_module = ModuleType("win32com")
        win32com_module.__path__ = []

        with mock.patch.dict("sys.modules", {
            "win32com": win32com_module,
            "win32com.client": client_module,
        }):
            with di._ExcelDisplayTextWorkbook("test.xlsx", ws.parent):
                self.assertEqual(excel_display_text(ws["N8"]), "March 2026")

        excel_workbook.Close.assert_called_once_with(SaveChanges=False)
        application.Quit.assert_called_once_with()
        self.assertFalse(hasattr(ws, "_excel_display_worksheet"))


class TestFilenameStoredAsDate(unittest.TestCase):
    """A filename like 1-2-16 that the spreadsheet turned into a date (DACHKO 1-2, H22)."""

    @staticmethod
    def _cell(value, number_format):
        from openpyxl import Workbook
        cell = Workbook().active["H22"]
        cell.value = value
        cell.number_format = number_format
        return cell

    def test_m_d_yy(self):
        self.assertEqual(date_cell_as_typed(self._cell(datetime.datetime(2016, 1, 2), "m-d-yy")), "1-2-16")
        self.assertEqual(date_cell_as_typed(self._cell(datetime.datetime(1956, 4, 1), "m-d-yy")), "4-1-56")

    def test_no_zero_padding(self):
        self.assertEqual(date_cell_as_typed(self._cell(datetime.datetime(2004, 11, 1), "mm-dd-yy")), "11-1-4")

    def test_other_orders_and_separators(self):
        self.assertEqual(date_cell_as_typed(self._cell(datetime.datetime(2016, 1, 2), "d.m.yyyy")), "2.1.2016")
        self.assertEqual(date_cell_as_typed(self._cell(datetime.datetime(2016, 1, 2), "[$-409]m/d/yy;@")),
                         "1/2/16")

    def test_unrecognized_format_falls_back_to_m_d_yy(self):
        self.assertEqual(date_cell_as_typed(self._cell(datetime.datetime(2024, 8, 2), "General")), "8-2-24")

    def test_case_row_keeps_typed_filename_and_notes_it(self):
        from openpyxl import Workbook
        ws = Workbook().active
        ws.title = "DACHKO 1-2"
        ws["A22"] = 16.0
        ws["B22"] = f"{_WS}/wiki/File:ДАЧкО_1-2-16.pdf"
        ws["H22"] = datetime.datetime(2016, 1, 2)
        ws["H22"].number_format = "m-d-yy"
        table = []
        add_case_page(False, False, "16", "A22", "A", None, ord("G"), "", "wiki", "1",
                      "DACHKO/1/2/16", "case", "2", "ДАЧкО/1/2", f"{_WS}/wiki/Архів:ДАЧкО/1/2",
                      table, 22, f"{_WS}/wiki/Архів:ДАЧкО/1/2/16", None,
                      "ДАЧкО/1/2/16", True, ws, None)
        page = table[0]
        self.assertEqual(page["docs_data"][0].get_field("filename"), "1-2-16")
        self.assertIn("filename in cell 'H22', sheet 'DACHKO 1-2' is stored as a date; read as '1-2-16'",
                      page["import_message"])

    def test_text_filename_is_unchanged(self):
        self.assertEqual(get_filename_cell_value(self._cell("0285-1-2", "General")), "0285-1-2")


class TestFileOnlyCaseRow(unittest.TestCase):
    """A case row with no case page link, only the file link in column B
    (DAKO R-5634-1, case 1010): the page is keyed by the case page url."""

    _FILE = f"{_WS}/wiki/Файл:ДАКО_P-5634-1-1010._1923._Акти.pdf"
    _PAGE = f"{_WS}/wiki/Архів:ДАКО/Р-5634/1/1010"

    def test_page_url_is_the_case_page(self):
        url, message = page_url_for_file_only_row("ДАКО/Р-5634/1/1010", self._FILE, "Document without a page")
        self.assertEqual(url, self._PAGE)
        self.assertEqual(message, f"Document without a page; page url set to {self._PAGE}, file link {self._FILE}")

    def test_case_page_link_is_unchanged(self):
        self.assertEqual(page_url_for_file_only_row("ДАКО/Р-5634/1/1010", self._PAGE, ""), (self._PAGE, ""))

    def test_file_stays_the_document(self):
        from openpyxl import Workbook
        ws = Workbook().active
        ws.title = "DAKO R-5634-1"
        ws["A7"] = 1010.0
        ws["B7"] = "Acts, death"
        ws["B7"].hyperlink = self._FILE
        ws["F7"] = "C3"
        url, message = page_url_for_file_only_row("ДАКО/Р-5634/1/1010", self._FILE, "Document without a page")
        table = []
        add_case_page(False, False, "1010", "B7", "A", None, ord("G"), message, "wiki", "R-5634",
                      "DAKO/R-5634/1/1010", "case", "1", "ДАКО/Р-5634/1", f"{_WS}/wiki/Архів:ДАКО/Р-5634/1",
                      table, 7, url, None, "ДАКО/Р-5634/1/1010", True, ws, None)
        page = table[0]
        self.assertEqual(page["url"], self._PAGE)
        self.assertEqual(page["doc_links"], [self._FILE])
        self.assertEqual(page["docs_data"][0].get_field("OLD_process_code"), "C3")


class TestNoLinkCaseRow(unittest.TestCase):
    """A case row with no link in the case number cell nor in the description
    cell (DAHEO R-434-1, case 44: the PDF is to be combined from links typed in
    Comments) is imported, keyed by the red-linked url of its case title."""

    _FUND = "https://kherson.archives.gov.ua/fond-r-434/"
    _PAGE = f"{_WS}/wiki/Архів:ДАХЕО-Р/R-434/1/44"

    def _pages(self, when_transcribed=None):
        from openpyxl import Workbook
        from birddog import database_importer as di
        ws = Workbook().active
        ws.title = "DAHEO R-434-1"
        for addr, value in {"A1": "DAHEO", "C1": "archive", "G1": "R-434", "H1": 1.0,
                            "K1": "change date:", "L1": "22 Nov 2026",
                            "N1": "reference date:", "O1": "22 Nov 2026",
                            "A2": "Statistical Bureau", "C3": "source:", "D3": self._FUND,
                            "A4": "Opus link(s):"}.items():
            ws[addr] = value
        ws["D3"].hyperlink = self._FUND
        headers = ["Case #, link", "Case description, file link", "Date(s)", "Doc type", "Content",
                   "Process", "Comments", "Priority file name", "Processor", "Pages processed",
                   "Other file name", "Processor", "Pages processed", "When transcribed",
                   "Extra language(s)"]
        for col, header in zip("ABCDEFGHIJKLMNO", headers):
            ws[f"{col}6"] = header
        ws["A7"] = 39.0
        ws["B7"] = "Case 39"
        ws["B7"].hyperlink = "https://kherson.archives.gov.ua/wp-content/uploads/2022/09/fr434_1_39.pdf"
        ws["A8"] = 44.0
        ws["B8"] = "Cards 44"
        ws["F8"] = "P1"
        ws["G8"] = "PDF created by combining 2 links: https://x/fr434_1_44_1.pdf + https://x/fr434_1_44_2.pdf"
        ws["H8"] = "R-434-1-44"
        ws["J8"] = 400
        if when_transcribed is not None:
            ws["N8"] = when_transcribed
            ws["N8"].number_format = "mmm yyyy"
        ws["A9"] = 45.0
        ws["B9"] = "Case 45"
        change_date_col = di.find_header_in_row(ws, 1, "I", "Z", di.CHANGE_DATE_HDR)
        ref_date_col = di.find_header_in_row(ws, 1, chr(change_date_col + 2), "Z", di.REF_DATE_HDR)
        with mock.patch.object(di._logger, "warning"):
            table = di.process_opus_sheet(ws, False, "DAHEO-R/R-434/1", "ДАХЕО-Р/R-434/1", "R-434", "1",
                                          self._FUND, change_date_col, ref_date_col)
        return {page["title"]: page for page in table}

    def test_row_with_curated_values_is_imported(self):
        page = self._pages()["ДАХЕО-Р/R-434/1/44"]
        self.assertEqual(page["url"], self._PAGE)
        self.assertEqual(page["availability"], "redlinked")
        self.assertIn("no link in the case row (cell 'A8', sheet 'DAHEO R-434-1'); page url built from the title",
                      page["import_message"])
        self.assertNotIn("Document without a page", page["import_message"])
        doc = page["docs_data"][0]
        self.assertEqual(doc.get_field("doc_url"), f"{self._PAGE}?{_RED}")
        self.assertEqual(doc.get_field("OLD_process_code"), "P1")
        self.assertEqual(doc.get_field("filename"), "R-434-1-44")
        self.assertEqual(doc.get_field("pages_processed"), 400)

    def test_when_transcribed_keeps_displayed_month_and_year(self):
        page = self._pages(datetime.datetime(2026, 3, 1))["ДАХЕО-Р/R-434/1/44"]
        self.assertEqual(page["docs_data"][0].get_field("when_transcribed"), "Mar 2026")

    def test_row_without_values_is_a_page_without_documents(self):
        page = self._pages()["ДАХЕО-Р/R-434/1/45"]
        self.assertEqual(page["url"], f"{_WS}/wiki/Архів:ДАХЕО-Р/R-434/1/45")
        self.assertEqual(page["docs_data"], [])

    def test_file_only_row_is_unchanged(self):
        page = self._pages()["ДАХЕО-Р/R-434/1/39"]
        self.assertEqual(page["url"], "https://kherson.archives.gov.ua/wp-content/uploads/2022/09/fr434_1_39.pdf")
        self.assertEqual(page["import_message"], "Document without a page")


class TestArchiveNameToCyrillic(unittest.TestCase):
    def test_daheo_p(self):
        from birddog.database_importer import archive_name_to_cyrillic
        self.assertEqual(archive_name_to_cyrillic("DAHEO-P"), "ДАХЕО-П")


class TestOpusSourceLinkCorrected(unittest.TestCase):
    """Sheet DAKO R-3050-2: the source link in D3 points to opus 1, its text to
    opus 2. The importer uses the text, and the title must follow it."""

    def _sheet(self, link):
        from openpyxl import Workbook
        ws = Workbook().active
        ws.title = "DAKO R-3050-2"
        ws["C3"] = "source:"
        ws["D3"] = f"{_WS}/wiki/Архів:ДАКО/Р-3050/2"
        ws["D3"].hyperlink = link
        return ws

    def test_title_follows_the_corrected_url(self):
        ws = self._sheet(f"{_WS}/wiki/Архів:ДАКО/Р-3050/1")
        title, _, url, message, _ = get_url_and_parent_title(ws, True, "DAKO-R/R-3050/2", "ДАКО/Р/R-3050/2")
        self.assertEqual(url, f"{_WS}/wiki/Архів:ДАКО/Р-3050/2")
        self.assertEqual(title, "ДАКО/Р-3050/2")
        self.assertIn("instead of the apparently wrong link", message)

    def test_matching_link_is_unchanged(self):
        ws = self._sheet(f"{_WS}/wiki/Архів:ДАКО/Р-3050/2")
        title, _, url, message, _ = get_url_and_parent_title(ws, True, "DAKO-R/R-3050/2", "ДАКО/Р/R-3050/2")
        self.assertEqual((title, url), ("ДАКО/Р-3050/2", f"{_WS}/wiki/Архів:ДАКО/Р-3050/2"))


if __name__ == "__main__":
    unittest.main()


class _LinkDB:
    """Just enough of a Database for link_pages_to_docs."""
    def __init__(self, existing=(), fail=None):
        self.links = {pid: set() for pid in existing}
        for pid in existing:
            self.links[pid].add(-1)          # some earlier link
        self.calls = []
        self.fail = fail or set()

    def scan(self, table, limit, cursor, fields, where):
        self.calls.append("scan")
        if "scan" in self.fail:
            raise FailedIO("down")
        ids = where.conditions[0][2]
        return [{"Id": i} for i in ids if self.links.get(i)], None

    def set_links(self, table, field, links):
        self.calls.append(("set", sorted(links)))
        if "set" in self.fail:
            raise FailedIO("down")
        for pid, targets in links.items():
            self.links[pid] = set(targets)

    def create_links(self, table, field, pid, targets):
        self.calls.append(("create", pid))
        self.links.setdefault(pid, set()).update(targets)


class TestLinkPagesToDocs(unittest.TestCase):
    def setUp(self):
        p = mock.patch("birddog.database_importer.time.sleep")
        p.start()
        self.addCleanup(p.stop)

    def test_new_pages_in_bulk_existing_pages_added_to(self):
        db = _LinkDB(existing=[2])
        link_pages_to_docs(db, {1: [10, 11], 2: [12], 3: [13]})
        self.assertEqual(db.calls, ["scan", ("set", [1, 3]), ("create", 2)])
        self.assertEqual(db.links, {1: {10, 11}, 2: {-1, 12}, 3: {13}})

    def test_bulk_failure_falls_back_to_one_at_a_time(self):
        db = _LinkDB(fail={"set"})
        link_pages_to_docs(db, {1: [10], 2: [11]})
        self.assertEqual([c for c in db.calls if c[0] == "create"], [("create", 1), ("create", 2)])
        self.assertEqual(db.links, {1: {10}, 2: {11}})

    def test_check_failure_links_one_at_a_time(self):
        db = _LinkDB(existing=[1], fail={"scan"})
        link_pages_to_docs(db, {1: [10], 2: [11]})
        self.assertNotIn("set", [c[0] for c in db.calls if isinstance(c, tuple)])
        self.assertEqual(db.links, {1: {-1, 10}, 2: {11}})

    def test_nothing_to_link(self):
        db = _LinkDB()
        link_pages_to_docs(db, {})
        self.assertEqual(db.calls, [])


class TestCheckColour(unittest.TestCase):
    def setUp(self):
        from openpyxl import Workbook

        self.ws = Workbook().active

    def test_returns_false_when_cells_have_no_color(self):
        self.ws["A3"] = "plain"

        self.assertEqual(check_colour(self.ws, 3, "A", 3), (False, "no background color or colored text found"))

    def test_reports_background_color_and_cell(self):
        from openpyxl.styles import PatternFill

        self.ws["B3"] = "filled"
        self.ws["B3"].fill = PatternFill(fill_type="solid", fgColor="FFFF0000")

        self.assertEqual(check_colour(self.ws, 3, "A", 3),
                         (True, "background color found in cell B3: rgb FFFF0000 (red)"))

    def test_reports_blue_background_color(self):
        from openpyxl.styles import PatternFill

        self.ws["B3"].fill = PatternFill(fill_type="solid", fgColor="FF0000FF")

        self.assertEqual(check_colour(self.ws, 3, "B", "B"),
                         (True, "background color found in cell B3: rgb FF0000FF (blue)"))

    def test_names_the_closest_color_for_an_rgb_shade(self):
        from openpyxl.styles import PatternFill

        self.ws["B3"].fill = PatternFill(fill_type="solid", fgColor="FFFF0100")

        self.assertEqual(check_colour(self.ws, 3, "A", 3),
                         (True, "background color found in cell B3: rgb FFFF0100 (red)"))

    def test_ignores_neutral_and_near_black_colors(self):
        from openpyxl.styles import Font, PatternFill

        for column, rgb in zip(("A", "B", "C"), ("FF202122", "FF808080", "FF101010")):
            self.ws[f"{column}3"].fill = PatternFill(fill_type="solid", fgColor=rgb)
            self.assertEqual(check_colour(self.ws, 3, column, column),
                             (False, "no background color or colored text found"))

        self.ws["D3"] = "muted"
        self.ws["D3"].font = Font(color="FF202122")
        self.assertEqual(check_colour(self.ws, 3, "D", "D"),
                         (False, "no background color or colored text found"))

    def test_ignores_indexed_font_color_when_workbook_palette_maps_it_to_black(self):
        from openpyxl.styles import Color, Font

        self.ws["A3"] = "black"
        self.ws["A3"].font = Font(color=Color(indexed=10))
        indexed_colors = list(self.ws.parent._colors)
        indexed_colors[10] = "FF000000"
        self.ws.parent._colors = tuple(indexed_colors)

        self.assertEqual(check_colour(self.ws, 3, "A", "A"),
                         (False, "no background color or colored text found"))

    def test_reports_indexed_font_color_when_workbook_palette_maps_it_to_red(self):
        from openpyxl.styles import Color, Font

        self.ws["A3"] = "red"
        self.ws["A3"].font = Font(color=Color(indexed=10))

        self.assertEqual(check_colour(self.ws, 3, "A", "A"),
                         (True, "colored text found in the cell A3: 'red', color indexed 10"))

    def test_ignores_blue_font_colors(self):
        from openpyxl.styles import Color, Font

        colors = (
            Color(rgb="FF0000FF"),
            Color(rgb="FF0563C1"),
            Color(indexed=12),
            Color(theme=10),
        )
        for column, color in zip(("A", "B", "C", "D"), colors):
            self.ws[f"{column}3"] = "hyperlink"
            self.ws[f"{column}3"].font = Font(color=color)

            with self.subTest(color=color.type):
                self.assertEqual(
                    check_colour(self.ws, 3, column, column),
                    (False, "no background color or colored text found"),
                )
