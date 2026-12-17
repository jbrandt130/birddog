import colorsys
import copy
import sys

import requests
import urllib3

# Forcefully patch the missing namespace back into the global requests module
sys.modules['requests.packages'] = requests
sys.modules['requests.packages.urllib3'] = urllib3

import datetime
import os
import random
import re
import time
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, quote, unquote, urlparse, urlunparse

from openpyxl import load_workbook
from openpyxl.utils import column_index_from_string
from PIL import ImageColor

from birddog.abstract_database import And, FailedIO, InvalidFieldValue
from birddog.log import get_logger
from birddog.utility import UKR_TO_LAT

try:
    from pywintypes import com_error as _ExcelComError
except ImportError:
    _ExcelComError = ()

DOC_WITHOUT_PAGE_MSG = "Document without a page"

DOC_ONLY_FIELDS_ALL_CAPS = [
    "OLD_doc_type",
    "OLD_content_code",
    "OLD_process_code",
]
DOC_ONLY_FIELDS = DOC_ONLY_FIELDS_ALL_CAPS + [
    "pages_processed",
    "processor",
    "when_transcribed",
    "language",
    "filename",
    "doc_url",
    "doc_url",
    "anomaly",
    "anomaly_comment"
]
# user-curated document fields: conflicting values for one document are logged
DOC_ATTRIBUTES = DOC_ONLY_FIELDS + ["comments"]
DOC_AND_PAGE_FIELDS = [
    "reference_date",
    "availability",
    "import_message",
    "last_imported",
    "level",
    "root_label",
    "label",
    "seq_label",
    "years",
    "description",
]


def _nearest_color_name(rgb: str) -> str | None:
    if len(rgb) != 6 or not re.fullmatch(r"[0-9A-Fa-f]{6}", rgb):
        return None

    red, green, blue = (int(rgb[index:index + 2], 16) for index in (0, 2, 4))

    def color_distance(name: str) -> float:
        candidate_red, candidate_green, candidate_blue = ImageColor.getrgb(name)[:3]
        red_mean = (red + candidate_red) / 2
        return (
            (2 + red_mean / 256) * (red - candidate_red) ** 2
            + 4 * (green - candidate_green) ** 2
            + (2 + (255 - red_mean) / 256) * (blue - candidate_blue) ** 2
        )

    return min(ImageColor.colormap, key=color_distance)


class DocumentDescription:
    def __init__(self, **kwargs):
        # Initialize the dictionary with the fixed keys set to None
        self.data = {field: None for field in DOC_ATTRIBUTES}

        # Populate with any valid initial values passed in
        for key, value in kwargs.items():
            self.set_field(key, value)

    def set_field(self, key, value):
        if key not in DOC_ATTRIBUTES:
            raise KeyError(
                f"set_field: invalid field '{key}'. Allowed fields are: {DOC_ATTRIBUTES}"
            )
        self.data[key] = value

    def get_field(self, key):
        if key not in DOC_ATTRIBUTES:
            raise KeyError(f"get_field: invalid field '{key}'.")
        return self.data[key]

    @classmethod
    def create_batch(
        cls, doc_urls: list[str], **common_fields
    ) -> list["DocumentDescription"]:

        records = []
        for doc_url in doc_urls:
            # Deepcopy common_fields to keep mutable values isolated per object
            data = copy.deepcopy(common_fields)
            data["doc_url"] = doc_url
            records.append(cls(**data))

        return records

    def __repr__(self):
        return f"Record({self.data})"


def copy_excluding_fields(source: dict, exclude_fields: list[str]) -> dict:
    excluded = set(exclude_fields)
    return {
        key: copy.deepcopy(value)
        for key, value in source.items()
        if key not in excluded
    }


def retry_on_transient_error(func, *args, max_retries=3, base_delay=2.0, max_delay=15.0, **kwargs):
    """
    Execute a function with exponential backoff retry for transient errors.

    Args:
        func: Function to execute
        *args: Arguments to pass to func
        max_retries: Maximum number of retry attempts (default 3)
        base_delay: Base delay in seconds for exponential backoff (default 2.0)
        max_delay: Maximum delay in seconds between retries (default 15.0)
        **kwargs: Keyword arguments to pass to func

    Returns:
        The result of func if successful

    Raises:
        The last exception if all retries exhausted
    """
    logger = get_logger()
    last_exception = None
    for attempt in range(max_retries + 1):
        try:
            return func(*args, **kwargs)
        except FailedIO as e:
            last_exception = e
            if attempt == max_retries:
                logger.error(f"All {max_retries} retries exhausted for {func.__name__}: {e}")
                raise

            # Calculate delay with exponential backoff and jitter
            delay = min(base_delay * (2 ** attempt), max_delay)
            # Add jitter: random value between 0.5 * delay and 1.5 * delay
            jittered_delay = delay * (0.5 + random.random())
            logger.warning(f"Transient error in {func.__name__} (attempt {attempt + 1}/{max_retries + 1}): {e}. "
                          f"Retrying in {jittered_delay:.1f}s...")
            time.sleep(jittered_delay)
        except Exception as e:
            # For non-transient errors, don't retry
            logger.error(f"Non-transient error in {func.__name__}: {e}")
            raise

    # This should never be reached, but just in case
    assert last_exception is not None
    raise last_exception


def would_create_cycle(parent_url, child_url, page_dict, visited=None):
    """
    Check if linking parent_url -> child_url would create a cycle in the page hierarchy.
    Returns True if a cycle would be created, False otherwise.

    Args:
        parent_url: URL of the proposed parent page
        child_url: URL of the proposed child page
        page_dict: Mapping of page URLs to page objects (each with 'parent_url' field)
        visited: Set of URLs visited in the current traversal (for recursion)

    Returns:
        bool: True if linking would create a cycle, False otherwise
    """
    if visited is None:
        visited = set()

    # Base cases
    if child_url in visited:
        return True  # Cycle detected

    if child_url == parent_url:
        return True  # Self-link creates cycle

    # Add current child to visited set for this traversal
    visited.add(child_url)

    # Get the child page to check its parent
    child_page = page_dict.get(child_url)
    if not child_page:
        visited.discard(child_url)
        return False  # Child page not found, no cycle possible

    # Check child's parent recursively
    child_parent_url = child_page.get("parent_url")
    if child_parent_url:
        # If the child's parent is the proposed parent, this link already exists
        # (redundant, not a cycle). Only flag it as a cycle if we'd be linking
        # to an ancestor other than the direct parent.
        if child_parent_url == parent_url:
            visited.discard(child_url)
            return False

        result = would_create_cycle(parent_url, child_parent_url, page_dict, visited.copy())
        visited.discard(child_url)
        return result

    visited.discard(child_url)
    return False  # No parent, so no cycle

from birddog.database import Database, timer
from birddog.database_updater import (
    domain_from_url,
    form_document_record,
    normalize_url,
)
from birddog.utility import utc_now_dt
from birddog.wiki import (
    WIKI_NAMESPACE,
    get_root_label,
    get_title,
    page_label,
    page_url_from_title,
    parent_title,
    sequential_page_label,
)

_ENABLE_CONSOLE_HIGHLIGHTING = os.name == "nt"  # console output highlighting
START_HDR_ROW = 5  #the headers are sometimes in row 5 and sometimes in row 6 or 7
END_HDR_ROW = 7
FIRST_OPUS_HDR1 = "Case #, link".upper()
FIRST_OPUS_HDR2 = "P#, link".upper()
FIRST_OPUS_HDR3 = "Index #, link".upper()
FIRST_OPUS_HDR4 = "NEW NUMBERING".upper()
FIRST_OPUS_HDR5 = "#".upper()
SECOND_OPUS_HDR = "Case description, file link".upper()
FIRST_FUND_HDR = "Opus #, link".upper()
SECOND_VOLUME_HDR = "Other case #".upper()
AVAILABILITY_HDR = "Availability".upper()
SRC_HDR = "source:".upper()
SRC_NO_COLON_HDR = "source".upper()
COMMENTS_HDR = "Comments".upper()
CHANGE_DATE_HDR = "change date:".upper()
REF_DATE_HDR = "reference date:".upper()
RED_SUBSTRING = "action=edit&redlink=1"  # it can be either &action=edit&redlink=1 or ?action=edit&redlink=1 in the end
_NS_PREFIX = f"{WIKI_NAMESPACE}:"

DESCRIPTION_COL_OFFS = 1
YEARS_COL_OFFS = 2
DOC_TYPE_COL_OFFS = 3
CONTENT_CODE_COL_OFFS = 4
PROCESS_CODE_COL_OFFS = 5

if _ENABLE_CONSOLE_HIGHLIGHTING:
    from colorama import Fore, init

    init()  # Windows fix
else:
    # stub out highlight directives
    class Fore:
        RESET = ""
        RED = ""
        GREEN = ""

_logger = get_logger()


def verify_opus_format(text: str):
    """Allowed format: containing an integer followed by a hyphen.

    - Returns tuple: (False, '0', '0') if not conforming.
    - Returns tuple: (True, integer_str, rest_of_str_after_hyphen) if conforming.
    - If the integer is preceded by a hyphen, the first returned string includes
      the two symbols preceding that integer.
    """
    pattern = r"(?:^|(?<=[\s-]))(\d+)-(.*)$"

    match = re.search(pattern, text)
    if match:
        str1 = match.group(1)
        str2 = match.group(2)
        start_pos = match.start(1)

        # If the integer is preceded by a hyphen, include the 2 preceding symbols
        if start_pos > 0 and text[start_pos - 1] == "-":
            prefix = text[max(0, start_pos - 2) : start_pos]
            str1 = prefix + str1

        return True, str1, str2

    return False, "", ""


def verify_fond_format(text: str):
    """
    Allowed formats:
    - Mix of letters (Latin or Cyrillic) and hyphens, optionally followed by an integer.
    - NEW/UPDATED: The letter/hyphen part can be completely absent (just an integer is accepted).

    Returns:
    - (True, integer) if the format matches.
    - (False, 0) otherwise.
    """
    # Pattern breakdown:
    # 1. (?:[a-zA-Z\u0400-\u04FF\-]+)? -> Optional mix of letters and hyphens
    # 2. (\d+)$                       -> Trailing integer

    pattern = r"^([a-zA-Z\u0400-\u04FF\-]+)?(\d+)$"

    match = re.match(pattern, text)
    if match:
        # match.group(2) captures the trailing integer
        return True, int(match.group(2))
    return False, 0


def strip_trailing_pattern(text: str) -> str:
    """Strips a trailing slash followed by any digits or dash/hyphen characters."""
    # \d matches any digit
    # \p{Dash_Punctuation} matches any Unicode dash/hyphen (requires Unicode flag or listing dash variants)
    return re.sub(r"/[0-9\-\u2010-\u2015\u2212]+$", "", text)


def parent_title_no_ns(title, wiki_spreadsheet, archive_unit_name):
    if wiki_spreadsheet:
        result = parent_title(title)
        if not result:
            return ""
        result = result.removeprefix(_NS_PREFIX)
        return result
    else:
        last_slash_pos = archive_unit_name.rfind('/')
        if last_slash_pos != -1:
            return archive_unit_name[0: last_slash_pos]
        else:
            raise ValueError(f"Archive unit name: {archive_unit_name} contains no slashes")


def get_case_id(cell_contents) -> str:
    """If the cell contents is a string representing a number,
    we return its integer part. Otherwise, we return the original string."""
    try:
        case_id_float = float(cell_contents)
        case_id = str(int(case_id_float))
        return case_id
    except ValueError:
        return cell_contents


def canonical_wiki_url(url: str) -> str:
    """Convert a MediaWiki index.php?title= URL to /wiki/Title style.

    A red link (index.php?title=X&action=edit&redlink=1) keeps its red link
    marker as /wiki/X?action=edit&redlink=1, so check_redlink and the document
    records can still tell the target page or file does not exist yet.
    """
    parsed = urlparse(url)
    if parsed.path != "/w/index.php" and not parsed.path.endswith("/w/index.php"):
        return url  # leave non‑index.php URLs unchanged

    qs = parse_qs(parsed.query)
    if not qs.get("title"):
        return url

    title = qs["title"][0]
    # For wikisource‑style /wiki/… paths (not /w/…)
    nice_path = f"/wiki/{title}"
    # quote path component if needed (e.g. non‑ASCII)
    nice_path = "/".join(quote(p, safe="") for p in nice_path.split("/"))

    url = urlunparse((
        parsed.scheme,
        parsed.netloc,
        nice_path,
        parsed.params,
        "",  # no query
        parsed.fragment,
    ))
    url = normalize_url(url)
    if qs.get("redlink") == ["1"]:
        url = f"{url}?{RED_SUBSTRING}"
    return url


def url_to_title(url: str) -> str:
    if "index.php" in url:
        query = urlparse(url).query
        params = parse_qs(query)
        if "title" in params:
            result = params["title"][0]
            ns_prefix = f"{WIKI_NAMESPACE}:"
            result = result.removeprefix(ns_prefix)
            return str(result)
    if "redlink" in url:
        url = urlparse(url).path
    return get_title(unquote(url), include_namespace=False)


def cell_to_title(cell, archive_unit_name) -> str:
    val = cell.value
    if isinstance(val, float):
        subunit_name = str(int(val))
    else:
        subunit_name = str(val).strip()
    return f"{archive_unit_name}/{subunit_name}"


def get_page_title_from_link(cell, wiki_spreadsheet, archive_unit_name, latin_archive_unit_name):
    if wiki_spreadsheet:
        if cell.hyperlink:
            url = cell.hyperlink.target.strip()
        else:
            if isinstance(cell.value, str):
                url = cell.value
            else:
                try:
                    url = str(int(float(cell.value)))
                    return url, url
                except ValueError:
                    return None, None

        str_contents = ""
        cell_contents = cell.value
        if cell_contents:
            if isinstance(cell_contents, (int, float)):
                str_contents = str(int(float(cell_contents)))
            else:
                str_contents = str(cell_contents)

        if 'wiki' in url:
            title = url_to_title(url)
        else:
            #for URLs like https://forum.j-roots.info/viewtopic.php?p=106843/5/1
            title = f"{archive_unit_name}/{str_contents}"
        latin_title = f"{latin_archive_unit_name}/{str_contents}"

        return title, latin_title
    else:
        title = cell_to_title(cell, archive_unit_name)
        latin_title = cell_to_title(cell, latin_archive_unit_name)
        return title, latin_title


def parse_hyphen_triplet(s: str):
    parts = s.split('-')
    if len(parts) != 3:
        return [], False
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return [], False
    return nums, True


def get_case_title(curr_parent_title, opus_name, cell, wiki_spreadsheet,
                   possible_hyphen_in_case_num, archive_unit_name, archive_unit_cyrillic_name):
    if wiki_spreadsheet:
        if possible_hyphen_in_case_num:
            # sometimes instead of a case number we have (fund)-(opus)-(case)
            three_numbers, is_triplet = parse_hyphen_triplet(cell.value)
            if is_triplet:
                title = f"{curr_parent_title}/{three_numbers[1]}/{three_numbers[2]}"
                return title, title

#        title = url_to_title(url)
        title = cell_to_title(cell, archive_unit_cyrillic_name)
        latin_title = cell_to_title(cell, archive_unit_name)

        if curr_parent_title not in title:
            value = cell.value
            if isinstance(value, float) and value.is_integer() or isinstance(value, int):
                case_id = get_case_id(value)
            else:
                case_id = value
            title = f"{curr_parent_title}/{opus_name}/{case_id}"
            latin_title = title
    else:
        title = cell_to_title(cell, archive_unit_cyrillic_name)
        latin_title = cell_to_title(cell, archive_unit_name)

    return latin_title, title


def get_cell_link(cell):
    return unquote(cell.hyperlink.target.strip()) if cell.hyperlink else ""


def add_to_message(message, addition):
    if message is None or message.strip() == "":
        message = addition
    else:
        message = message + "; " + addition
    return message


def string_contains_part(link, necessary_part, strict_equality):
    # does the link contain the necessary part?
    contains = necessary_part in link
    if not contains:
        #replaces all the hyphens and all the underscores in the link with a slash
        modified_link = link.replace('-', '/').replace('_', '/')
        contains = necessary_part in modified_link

    necessary_part1 = re.sub(r"[^0-9/]+", "", necessary_part)
    if not contains:
        # try without letters
        contains = necessary_part1 in link
        
    if not contains:
        # try space and slash separated substrings
        subparts = re.split(r"[ /-]+", necessary_part)
        contains = True
        for subpart in subparts:
            contains = contains and re.sub(r'[^0-9/]+', '', subpart) in link

    if not contains and not strict_equality:
        #try without zeros
        link_no_zeros = link.replace('0', '')  # Removes all '0's
        contains = necessary_part1 in link_no_zeros
        if not contains:
            necessary_part1 = necessary_part1.replace('0', '')  # Removes all '0's
            contains = necessary_part1 in link_no_zeros
            if not contains:
                #try replacing '-' with slash
                link_no_zeros = link_no_zeros.replace('-', '/')
                contains = necessary_part1 in link_no_zeros

    return contains


def consistent_link(cell, cell_address, archive_unit_name, sheet_title, wiki_spreadsheet, import_message):
    """Checks whether the cell contents and the link coincide,
    and that the address contains the fund and opus name when relevant"""
    slash_posit = archive_unit_name.find('/')
    necessary_part = archive_unit_name[slash_posit + 1:] if slash_posit != -1 else ''

    contents = unquote(str(cell.value).strip())
    mess = ""  # default
    link = ""  # default
    if cell.hyperlink:
        link = unquote(cell.hyperlink.target.strip())
        coincides = link == contents
        link_contains_necessary_part = string_contains_part(link, necessary_part, wiki_spreadsheet)
        if coincides:
            if not link_contains_necessary_part and wiki_spreadsheet:
                mess = (f"cell {cell_address} in worksheet '{sheet_title}' contents and link '{contents}'"
                        f" were supposed to include '{necessary_part}'")
        else:
            #contents vs link
            if '/forum.j-roots.info' in link:
                mess = (f"the link '{link}' in cell {cell_address}, sheet '{sheet_title}',"
                        f" differs from its contents '{contents}'")
            elif link_contains_necessary_part:
                mess = (f"using the link '{link}' in cell {cell_address}, sheet '{sheet_title}',"
                        f" that differs from its contents '{contents}'")
            elif string_contains_part(contents, necessary_part, wiki_spreadsheet):
                mess = (f"using the contents '{contents}' in cell {cell_address}, sheet '{sheet_title}',"
                        f" instead of the apparently wrong link '{link}'")
                link = contents
            else:
                mess = f"the link '{link}' in cell {cell_address} in sheet '{sheet_title}' is apparently wrong"
                if wiki_spreadsheet:
                    raise TypeError(mess)
    elif contents != "":
        if contents.upper().startswith('HTTP'):
            link = contents
            mess = f"cell {cell_address} in sheet '{sheet_title}' does not have a link, using instead its contents '{contents}'"
        else:
            mess = f"cell {cell_address} in sheet '{sheet_title}' does not have a link and contains text '{contents}'"
    else:
        mess = f"cell {cell_address} in sheet '{sheet_title}' does not have a link"
        raise TypeError(mess)

    import_message = add_to_message(import_message, mess)
    return link, import_message


def get_cell_value(cell, capitalized=False) -> str:
    value = cell.value
    if value is None:
        return ""

    if isinstance(value, float):
        value = int(value)
    if not isinstance(value, str):
        value = str(value)
    value = value.strip()
    if capitalized:
        value = value.upper()

    return value


def parse_http_list(s: str):
    # separators - comma, semicolon, and "and" with optional spaces before/after
    # we exclude commas that are followed by an underscore, because that is what we have in cell 'B4', sheet 'fund 315',
    # spreadsheet DAHMO-D-wiki-20260415.xlsx
    # we also exclude commas followed by optional spaces and a Cyrillic character,
    # because that is what we have in cell 'B4', sheet 'fund 1517', spreadsheet DAKO-D-general-wiki-20260417.xlsx
    parts = re.split(r"\s*and\s*|,(?!_|[\t ]*[\u0400-\u04FF])|;", s)
    # Filter out empty strings (from consecutive separators)
    parts = [p.strip() for p in parts if p.strip()]
    parts = [canonical_wiki_url(p.strip()) for p in parts]
    if len(parts) > 1 and all(part.upper().startswith('HTTP') for part in parts):
        return parts
    return [canonical_wiki_url(s)]


def get_cell_link_or_str(ws, cell_addr: str, import_message: str,
                         check_contents: bool = True) -> tuple[str, list[str]]:
    cell = ws[cell_addr]
    contents = get_cell_link(cell)
    if contents:
        result = [contents]
    else:
        result =[]
    mess = ""
    used_contents = False
    if not result and check_contents:
        contents = get_cell_value(cell)
        if contents:
            result = [contents]
            used_contents = True
    if result:
        first_item = result[0]
        result = parse_http_list(first_item)
        if len(result) > 1:
            _logger.info(f"{len(result)} links in cell {cell_addr}")
        elif result[0] and used_contents and result[0].upper().startswith('HTTP') and '4' not in cell_addr:
            #Oxana asks not to issue this message for links in cell B4
            mess = f"no document link in cell {cell_addr}, using the cell contents '{result[0]}'"

        for res in result:
            looks_like_a_link = res.upper().startswith('HTTP') and string_ends_with_file_ext(res)
            if not looks_like_a_link and ' ' in res:
                mess = f"Document link '{res}' in cell '{cell_addr}', sheet '{ws.title}' may contain comments"
    if mess:
        _logger.warning(mess)
        import_message = add_to_message(import_message, mess)
    return import_message, result

def string_ends_with_file_ext(s: str):
    s = s.upper()
    return s.endswith((".PDF", ".DJVU", ".ZIP"))


_COMMONS_UPLOAD_RE = re.compile(
    r"^https?://upload\.wikimedia\.org/wikipedia/commons/(?:thumb/)?[0-9a-f]/[0-9a-f]{2}/([^/?#]+)")


def commons_file_url_from_upload(url: str) -> str:
    """A raw Commons file url (upload.wikimedia.org/wikipedia/commons/a/ab/Name.pdf,
    or a thumbnail of it) as its file page url, the form birddog stores the
    document under; any other url is returned unchanged."""
    match = _COMMONS_UPLOAD_RE.match(url or "")
    if not match:
        return url
    name = unquote(match.group(1)).replace(" ", "_")
    return f"https://commons.wikimedia.org/wiki/File:{name}"


def get_doc_links(ws, cell_addr: str, import_message: str, archive_unit_link: str,
                  note_self_link: bool = False):
    """Document links in cell_addr for the page archive_unit_link. With
    note_self_link (case rows), a link to the page itself rather than a file is
    noted in the import message: the row's curated values then sit on a
    self-link record until the updater finds the page's file."""
    modified_import_message, cell_links = get_cell_link_or_str(ws, cell_addr, import_message, False)
    if not cell_links:
        return modified_import_message, []
    cell_links = [commons_file_url_from_upload(link) for link in cell_links]
    ar1 = 'Архіви/'
    ar2 = 'Архів:'
    # we compare the strings up to replacement of ar1 with ar2
    archive_unit_link_replaced = canonical_wiki_url(archive_unit_link.rstrip(" /").replace(ar1, ar2))

    # a red link (page or file not created yet) is judged by its bare url; the
    # marker stays on the returned links so the document records can use it
    archive_unit_link_replaced = is_url_redlinked(archive_unit_link_replaced)[1]

    doc_without_page = DOC_WITHOUT_PAGE_MSG in modified_import_message
    real_doc = True
    doc_page_links_coincide = False
    if isinstance(cell_links, list) and len(cell_links) == 1:
        cell_link_replaced = is_url_redlinked(cell_links[0])[1].rstrip(" /").replace(ar1, ar2)
        doc_page_links_coincide = (cell_link_replaced in archive_unit_link_replaced or
                                   archive_unit_link_replaced in cell_link_replaced)
        if not doc_without_page:
            real_doc = string_ends_with_file_ext(cell_link_replaced)
            if note_self_link and doc_page_links_coincide and not real_doc:
                mess = (f"file link in cell '{cell_addr}', sheet '{ws.title}' is the page itself, "
                        "not a file")
                modified_import_message = add_to_message(modified_import_message, mess)
                _logger.warning(mess)
                return modified_import_message, cell_links

    if not real_doc and not doc_page_links_coincide:
        mess = (f" Link {cell_links} in cell '{cell_addr}', sheet '{ws.title}' "
                f"differs from the page url {archive_unit_link}")
        modified_import_message = add_to_message(modified_import_message, mess)
        _logger.warning(mess)

    return modified_import_message, cell_links


def get_cell_int_value(cell):
    value = get_cell_value(cell)
    if not value:
        return 0

    return int(value)


class _ExcelDisplayTextWorkbook:
    """Optionally attach Excel worksheets so cell readers can use Range.Text."""

    _WORKSHEET_ATTR = "_excel_display_worksheet"
    _MISSING = object()

    def __init__(self, filepath, workbook):
        self.filepath = filepath
        self.openpyxl_workbook = workbook
        self.application = None
        self.excel_workbook = None
        self.attached_worksheets = []

    def __enter__(self):
        try:
            from win32com.client import DispatchEx
        except ImportError:
            return self

        try:
            self.application = DispatchEx("Excel.Application")
            self.application.Visible = False
            self.application.DisplayAlerts = False
            self.application.AutomationSecurity = 3  # msoAutomationSecurityForceDisable
            self.excel_workbook = self.application.Workbooks.Open(
                Filename=os.path.abspath(self.filepath),
                UpdateLinks=0,
                ReadOnly=True,
                IgnoreReadOnlyRecommended=True,
                AddToMru=False,
            )
            for worksheet in self.openpyxl_workbook.worksheets:
                try:
                    excel_worksheet = self.excel_workbook.Worksheets(worksheet.title)
                except _ExcelComError as error:
                    _logger.warning(
                        "Could not attach Excel worksheet '%s' for display text: %s",
                        worksheet.title, error,
                    )
                    continue
                previous = getattr(worksheet, self._WORKSHEET_ATTR, self._MISSING)
                self.attached_worksheets.append((worksheet, previous))
                setattr(worksheet, self._WORKSHEET_ATTR, excel_worksheet)
        except _ExcelComError as error:
            _logger.warning("Excel display text is unavailable for %s: %s", self.filepath, error)
            self._cleanup()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self._cleanup()

    def _cleanup(self):
        for worksheet, previous in reversed(self.attached_worksheets):
            if previous is self._MISSING:
                try:
                    delattr(worksheet, self._WORKSHEET_ATTR)
                except AttributeError:
                    pass
            else:
                setattr(worksheet, self._WORKSHEET_ATTR, previous)
        self.attached_worksheets.clear()

        if self.excel_workbook is not None:
            try:
                self.excel_workbook.Close(SaveChanges=False)
            except _ExcelComError as error:
                _logger.warning("Could not close the Excel workbook: %s", error)
            self.excel_workbook = None
        if self.application is not None:
            try:
                self.application.Quit()
            except _ExcelComError as error:
                _logger.warning("Could not close the Excel application: %s", error)
            self.application = None


def excel_display_text(cell) -> str | None:
    """Return the cell's rendered text from Excel, or None if Excel is unavailable."""
    excel_worksheet = getattr(cell.parent, _ExcelDisplayTextWorkbook._WORKSHEET_ATTR, None)
    if excel_worksheet is None:
        return None
    try:
        text = excel_worksheet.Range(cell.coordinate).Text
    except _ExcelComError as error:
        _logger.warning("Could not read Excel display text for cell %s: %s", cell.coordinate, error)
        return None
    return str(text) if text is not None else None


_DATE_FORMAT_PART_RE = re.compile(r"y+|m+|d+", re.IGNORECASE)


def date_cell_as_typed(cell) -> str:
    """Rebuild the text a spreadsheet turned into a date when it was typed.

    A filename such as 1-2-16 typed into a cell is stored by Excel / Google
    Sheets as the date 2016-01-02 with a date number format (m-d-yy), so it
    still looks like 1-2-16 in the sheet. Rebuild it from the cell's number
    format, without zero padding (11-1-4, not 11-1-04).
    """
    value = cell.value
    number_format = re.sub(r"\[[^]]*]|;@", "", cell.number_format or "")
    parts = _DATE_FORMAT_PART_RE.findall(number_format)
    if sorted(p[0].lower() for p in parts) != ["d", "m", "y"]:
        number_format, parts = "m-d-yy", ["m", "d", "yy"]
    text, rest = "", number_format
    for part in parts:
        before, _, rest = rest.partition(part)
        kind = part[0].lower()
        if kind == "y":
            number = value.year % 100 if len(part) <= 2 else value.year
        elif kind == "m":
            number = value.month
        else:
            number = value.day
        text += before.replace("\\", "").replace('"', "") + str(number)
    return text


def get_filename_cell_value(cell) -> str:
    display_text = excel_display_text(cell)
    if display_text is not None:
        return display_text
    if isinstance(cell.value, (datetime.date, datetime.datetime)):
        return date_cell_as_typed(cell)
    return get_cell_value(cell)


def when_transcribed_as_text(cell) -> str:
    display_text = excel_display_text(cell)
    if display_text is not None:
        return display_text
    value = cell.value
    if isinstance(value, (datetime.date, datetime.datetime)):
        number_format = re.sub(r"\[[^]]*]", "", cell.number_format or "").split(";")[0].strip()
        month_year = re.fullmatch(r"(m{3,4})(\s+)(y{2,4})", number_format, re.IGNORECASE)
        if month_year:
            month_format, separator, year_format = month_year.groups()
            month = value.strftime("%b" if len(month_format) == 3 else "%B")
            year = value.strftime("%y" if len(year_format) == 2 else "%Y")
            return f"{month}{separator}{year}"
        return value.strftime("%Y-%m-%d")
    return str(value) if value else ""


def combine_cell_value(cell1, cell2):
    result = ",".join(filter(None, (get_cell_value(cell1), get_cell_value(cell2))))

    return result if result else None


def _is_neutral_or_near_black(rgb: str) -> bool:
    if not re.fullmatch(r"[0-9A-Fa-f]{8}", rgb):
        return False

    red, green, blue = (int(rgb[index:index + 2], 16) for index in (2, 4, 6))
    brightest = max(red, green, blue)
    return (
        brightest <= 40
        or brightest - min(red, green, blue) <= max(12, brightest * 0.08)
    )


def _is_blue(rgb: str) -> bool:
    if not re.fullmatch(r"(?:[0-9A-Fa-f]{6}|[0-9A-Fa-f]{8})", rgb):
        return False

    rgb = rgb[-6:]
    red, green, blue = (int(rgb[index:index + 2], 16) for index in (0, 2, 4))
    hue, saturation, _ = colorsys.rgb_to_hsv(red, green, blue)
    return 0.52 <= hue <= 0.75 and saturation >= 0.2


def _describe_excel_color(color, ignore_blue: bool, *, ignore_default_theme: bool = False,
                          indexed_colors: tuple[str, ...] | None = None) -> str | None:
    if color is None or color.type == "auto":
        return None

    value = getattr(color, color.type, None)
    if value is None or value == "00000000" or value == 64:
        return None
    rgb = value if color.type == "rgb" and isinstance(value, str) else None
    if (
        color.type == "indexed"
        and isinstance(value, int)
        and indexed_colors
        and 0 <= value < len(indexed_colors)
    ):
        rgb = indexed_colors[value]
    if color.type == "theme" and value == 0:
        return None
    if rgb and rgb[-6:].upper() == "FFFFFF":
        return None
    if rgb and _is_neutral_or_near_black(rgb):
        return None
    if ignore_blue and (
        (color.type == "theme" and value == 10)
        or (rgb and _is_blue(rgb))
    ):
        return None
    if ignore_default_theme and color.type == "theme" and value == 1:
        return None

    description = f"{color.type} {value}"
    if color.type == "rgb" and isinstance(value, str):
        name = _nearest_color_name(value[-6:])
        if name:
            description += f" ({name})"
    return description


def check_colour(ws, r: int, start_column: str | int, finish_column: str | int) -> tuple[bool, str|None]:
    start = column_index_from_string(start_column) if isinstance(start_column, str) else start_column
    finish = column_index_from_string(finish_column) if isinstance(finish_column, str) else finish_column
    indexed_colors = getattr(ws.parent, "_colors", None)

    for column in range(start, finish + 1):
        cell = ws.cell(row=r, column=column)
        if cell.fill.fill_type:
            for fill_color in (cell.fill.fgColor, cell.fill.bgColor):
                color = _describe_excel_color(
                    fill_color, False, indexed_colors=indexed_colors
                )
                if color:
                    msg = f"background color found in cell {cell.coordinate}: {color}"
                    _logger.info(msg)
                    return True, msg

        if cell.value is not None:
            color = _describe_excel_color(
                cell.font.color,
                True,
                ignore_default_theme=True,
                indexed_colors=indexed_colors,
            )
            if color:
                msg = f"colored text found in the cell {cell.coordinate}: {cell.value!r}, color {color}"
                _logger.info(msg)
                return True, msg

    return False, None


def is_url_redlinked(url):
    is_redlinked = False  #default
    naked_url = url  #default
    index = url.find(RED_SUBSTRING)
    if index != -1:
        is_redlinked = True
        # it can be either &action=edit&redlink=1 or ?action=edit&redlink=1 in the end
        naked_url = url[:index - 1]

    return is_redlinked, naked_url


def doc_link_availability(doc_link: str, page_url: str, page_availability: str | None) -> tuple[str, str | None]:
    """Return (bare doc link, availability) for a document linked from a page.

    A document's availability follows its own link: a red link means the file
    (or page) has not been created yet. A red-linked page does not make the
    files it links red; only a doc that is the page itself (a self-link) keeps
    the page's red status. Otherwise, the page's availability carries over.
    """
    is_redlinked, naked_link = is_url_redlinked(doc_link)
    if is_redlinked:
        return naked_link, "redlinked"
    if page_availability == "redlinked" and naked_link.rstrip("/") != (page_url or "").rstrip("/"):
        return naked_link, "linked"
    return naked_link, page_availability


_UNLINKED_COMMENT_RE = re.compile(r"^unlinked\b|\bunlinked\W*$")


def check_redlink(page: dict) -> dict:
    availability = normalize_availability_value(page.get("availability", "linked"))
    url = page["url"]
    is_redlinked, naked_url = is_url_redlinked(url)
    if is_redlinked:
        # if the URL contains a red_substring, availability status is "redlinked"
        url = naked_url
        availability = "redlinked"
        page["url"] = url

    # a row the team marked "unlinked" in the comments column (and gave no
    # process code) is deliberately left without a page. The page dicts carry
    # these as "comments" and "OLD_process_code". The word may come with a
    # reason ("unlinked - unnecessary description file", "unnecessary
    # description file - unlinked"), so a comment starting or ending with it
    # counts. One merely mentioning it ("linked to page with 2 unlinked
    # opuses") does not.
    comments = (page.get("comments") or "").strip().lower()
    if availability != "unlinked" and not page.get("OLD_process_code") \
            and _UNLINKED_COMMENT_RE.search(comments):
#        _logger.info(f"Availability changed from {availability} to 'unlinked' for {page.get("title", "")}")
        availability = "unlinked"

    page["availability"] = availability

    return page


def delete_part_between_hyphen_and_slash(s: str) -> str:
    # Get part before first slash
    if "/" not in s:
        part_before_slash = s
        part_after_slash = ''
    else:
        part_before_slash = s.split("/", 1)[0]
        part_after_slash = '/' + s.split("/", 1)[1]

    # Get part before first hyphen from the part before the slash
    result = s #default
    if "-" in part_before_slash:
        part_before_hyphen = part_before_slash.split("-", 1)[0]
        if len(part_before_hyphen) + 2 == len(part_before_slash):
            # in other words, between the hyphen and the slash there is ony 1 symbol
            result = part_before_hyphen + part_after_slash

    return result


PARENT_LIST_LABEL = "[parent list]"
NO_FILE_LINK_MSG = "no file link; curated values kept on a self-link record"


def merge_descriptions(sheet_description: str, list_description: str | None) -> str:
    """OLD_description of a fund or opus page described both in its own sheet
    (A2) and in its parent's list: the sheet text, then the list text when it
    says something else."""
    if not list_description or " ".join(list_description.split()) == " ".join(sheet_description.split()):
        return sheet_description
    return f"{sheet_description}\n{PARENT_LIST_LABEL} {list_description}"


def add_page(page_with_docs: dict, page_table: list[dict]) -> None:
    """Merge a page entry into the page_table by title.
    If update_existing_page is True and a page with the necessary URL already exists,
    we update it instead of adding a new one.
    """
    #(re)set some fields
    page_with_docs = check_redlink(page_with_docs)
    url = page_with_docs["url"]
    url = canonical_wiki_url(url)
    page_with_docs["url"] = url
    # a red-linked parent's url is stored without the marker; match that here
    parent_url = page_with_docs.get("parent_url")
    if isinstance(parent_url, str) and parent_url:
        page_with_docs["parent_url"] = canonical_wiki_url(is_url_redlinked(parent_url)[1])
    page_with_docs["domain"] = domain_from_url(url)
    page_with_docs["last_imported"] = str(utc_now_dt().replace(microsecond=0))
    page_with_docs["label"] = delete_part_between_hyphen_and_slash(page_with_docs["label"])
    # the spreadsheet description, kept when the updater refreshes description from the wiki
    page_with_docs["OLD_description"] = page_with_docs.get("description") or None

    # copy the page fields
    page_table_entry = copy_excluding_fields(page_with_docs, DOC_ONLY_FIELDS)
    # add a list of page fields
    doc_links = page_with_docs["doc_links"]
    docs_data = DocumentDescription.create_batch(
        doc_links,
        OLD_doc_type=page_with_docs.get("OLD_doc_type"),
        OLD_content_code=page_with_docs.get("OLD_content_code"),
        OLD_process_code=page_with_docs.get("OLD_process_code"),
        pages_processed=page_with_docs.get("pages_processed"),
        processor=page_with_docs.get("processor"),
        when_transcribed=page_with_docs.get("when_transcribed"),
        language=page_with_docs.get("language"),
        filename=page_with_docs.get("filename"),
        comments=page_with_docs.get("comments"),
        anomaly=page_with_docs.get("anomaly"),
        anomaly_comment=page_with_docs.get("anomaly_comment"),
    )
    page_table_entry["docs_data"] = docs_data

    # look for a page with this URL
    existing_page = next((item for item in page_table if item.get("url") == url), None)
    if existing_page:
        # update the existing page
        comments = page_table_entry["comments"]
        if comments:
            existing_comments = existing_page["comments"]
            if existing_comments:
                if existing_comments != comments:
                    existing_page["comments"] = f"{existing_comments}; {comments}"
            else:
                existing_page["comments"] = comments
        if docs_data:
            existing_doc_data = existing_page.get("docs_data", [])
            existing_doc_links = existing_page.get("doc_links", [])
            if existing_doc_data:
                docs_data = docs_data + existing_doc_data
                doc_links = doc_links + existing_doc_links
            # get rid of duplicates
            docs_data = list({doc.get_field("doc_url"): doc for doc in docs_data}.values())
            existing_page["docs_data"] = docs_data
            doc_links = list(set(doc_links))
            existing_page["doc_links"] = doc_links
        description = page_table_entry["description"]
        if description:
            # the sheet's own description (A2) wins over the parent list's
            # one; when they differ OLD_description keeps both
            existing_description = existing_page.get("description", "")
            existing_page["description"] = description
            existing_page["OLD_description"] = merge_descriptions(description, existing_description)
        return

    page_table.append(page_table_entry)


def normalize_to_int_str(s: str) -> str:
    # Check if integer
    if re.fullmatch(r'-?\d+', s):
        return str(int(s))

    # Check if float that converts to integer
    if re.fullmatch(r'-?\d+(\.\d+)?', s):
        try:
            f = float(s)
            if f.is_integer():
                return str(int(f))
        except ValueError:
            pass

    return s

def irregular_url(url: str) -> bool:
    # URLs in these domains do not contain fond number etc
    return ('drive.google.com' in url or 'alexkrakovsky.direct.quickconnect.to' in url or
            'gov.ua/files/' in url or 'forum.j-roots.info' in url or '.gov.ua/inventories/' in url or
            'gov.ua/?page_id=' in url)


def log_strange_parsing_result(ws, r, cell, subunits: list[str], url: str, wiki_spreadsheet: bool, level: str):
    match level:
        case "opus":
            lower_level = "case"
        case "archive":
            lower_level = "fund"
        case _:
            message = f"Illegal level {level}"
            _logger.error(message)
            raise ValueError(message)

    if irregular_url(url):
        # URLs in these domains do not contain fond number etc
        return lower_level

    num_results = len(subunits)
    normalized_val = normalize_to_int_str(str(cell.value))

    match num_results:
        case 1:
            if wiki_spreadsheet and normalized_val not in url:
                return lower_level

        case 0:
            pass

        case _:
            _logger.warning(f"Irregular {lower_level} number '{normalized_val}', sheet='{ws.title}', "
                     f"row={r} - splitting to {subunits}")

    return lower_level


def get_url_from_2_cells(unit_num_cell, unit_descr_cell) -> tuple[str, bool]:
    cell_to_use = unit_num_cell
    in_first_cell = True
    if cell_to_use.hyperlink is None:
        cell_to_use = unit_descr_cell
        in_first_cell = False
    if cell_to_use.hyperlink is None:
        return "", in_first_cell

    hyperlink = cell_to_use.hyperlink
    url = unquote(hyperlink.target.strip())
    url = canonical_wiki_url(url)

#    if hyperlink.location is not None:
#        url = f"{url}#{hyperlink.location}"
    return url, in_first_cell


def parse_cell_integers(fund_num_cell, fund_descr_cell, archive_latin_name) -> tuple[list[Any], str, bool]:
    """
    Parses an openpyxl cell value into a list of integers based on specific rules.
    If no link found in both fund_num_cell, fund_descr_cell, the resulting list is empty


    Rules:
    1. Float that is integer (e.g., 41.0) -> [41]; integer -> integer
    2. String with comma-separated integers (e.g., "41, 42") -> [41, 42]
    3. datetime object -> [day, month]
    4. String range "10-13" -> [10, 11, 12, 13]
    5. Otherwise -> []
    All the integers are converted to strings.
    For IMFE archive, the fund ID includes hyphens, like 14-8.

    Args:
        fund_num_cell: openpyxl.cell.cell.Cell object
        fund_descr_cell: openpyxl.cell.cell.Cell object
        archive_latin_name: Archive name in Latin letters, used for archive-specific parsing rules.

    Returns:
        1) list[str]: List of parsed integers converted to strings
        2) str: the url from one of the two input cells.
    """
    value = fund_num_cell.value
    if value is None:
        return [], "", False

    url, in_first_cell = get_url_from_2_cells(fund_num_cell, fund_descr_cell)
    if url == "":
        return [], "", in_first_cell

    # Case 1: Float that is integer
    if isinstance(value, float) and value.is_integer():
        return [str(int(value))], url, in_first_cell

    # Case 1: integer
    if isinstance(value, int):
        return [str(value)], url, in_first_cell

    # Case 2 & 4: Convert to string and parse
    s = str(value).strip()

    if '-' in s:
        if archive_latin_name == 'IMFE':
            return [s], url, in_first_cell

        if re.match(r'^\d+-\d+$', s):
            # Case 4: Range like "10-13"
            try:
                start, end = map(int, s.split('-'))
                return [str(x) for x in list(range(start, end + 1))], url, in_first_cell
            except ValueError:
                pass
        pattern = r'^[A-Z]-[1-9]\d*$'
        is_prefixed_number = bool(re.match(pattern, s))
        if is_prefixed_number:
            return [s], url, in_first_cell

    # Case 2: Comma-separated "41, 42"
    if ',' in s:
        parts = [p.strip() for p in s.split(',')]
        ints = []
        for p in parts:
            try:
                num = float(p)
                if num.is_integer():
                    ints.append(str(int(num)))
            except ValueError:
                pass
        if ints:
            return ints, url, in_first_cell

    # Case 4: datetime -> [day, month]
    if isinstance(value, datetime.datetime):
        return [str(value.day), str(value.month)], url, in_first_cell

    if not in_first_cell:
        return [s], url, in_first_cell

    return [], "", in_first_cell


def is_series_of_case_numbers(s: str, ignore_parts: bool) -> tuple[bool, int, bool]:
    """Case number should include digits but may also include letters.
    Case numbers are separated by hyphens."""
    s = s.strip()
    inconsistent_parts = False
    if not isinstance(s, str) or not s:
        return False, 0, inconsistent_parts

    parts = s.split('-')
    num_parts = len(parts)
    if any(part == '' for part in parts):
        return False, num_parts, inconsistent_parts

    only_integers_found = False
    integers_and_letters_found = False
    for part in parts:
        if re.fullmatch(r'\d+', part):
            only_integers_found = True
            continue
        if re.fullmatch(r'\d+\.\d+', part) and float(part).is_integer():
            only_integers_found = True
            continue
        if any(ch.isdigit() for ch in part):
            integers_and_letters_found = True
            continue
        return False, num_parts, inconsistent_parts

    if ignore_parts:
        return True, 1, False

    inconsistent_parts = only_integers_found and integers_and_letters_found
    if inconsistent_parts:
        #DAOO-D-wiki-20260413 sheet DAOO 1-191 contains case number 1-T2
        return True, 1, inconsistent_parts

    return True, num_parts, inconsistent_parts


def find_header_in_row(ws, row, start_col, end_col, header):
    """Find a cell with the given header in the given row of the given worksheet.
    Returns the column if found, None otherwise."""
    start_ord = ord(start_col)
    end_ord = ord(end_col)
    for i in range(start_ord, end_ord + 1):
        cell_addr = f"{chr(i)}{row}"
        contents = get_cell_value(ws[cell_addr], True)
        if not contents:
            continue
        if header in contents:
            return i
    return None


def find_header_in_col(ws, start_row, end_row, col, headers):
    """Find a cell with one of the given headers in the given column of the given worksheet.
    Returns 1) the row if found, None otherwise.
            2) The header found """
    for header in headers:
        for i in range(start_row, end_row + 1):
            cell_addr = f"{col}{i}"
            contents = get_cell_value(ws[cell_addr], True)
            if not contents:
                continue
            if contents == header:
                return i, header
            if header == FIRST_OPUS_HDR4 and contents and header in contents:
                # it can be something like "NEW NUMBERING (listed here 06/2025)"
                return i, header
    return None, None


def get_source_type(ws):
    #it is usually in C1, but it may occur also in E1
    start_ord = ord("C")
    end_ord = ord("E")
    source_type = None  #default
    for i in range(start_ord, end_ord + 1):
        cell_addr = f"{chr(i)}1"
        source_type = get_cell_value(ws[cell_addr])
        if not source_type:
            continue

        #it is sometimes "archive" instead of "archives"
        if source_type.startswith("archive"):
            source_type = "archives"
        elif source_type.startswith("wiki"):
            source_type = "wiki"
        else:
            source_type = "other"
        break
    return source_type


def get_dates(ws, archive_name, change_date_col, ref_date_col):
    change_date = get_cell_value(ws[f"{chr(change_date_col + 1)}1"])  # default L1
    timestamp = get_cell_value(ws[f"{chr(ref_date_col + 1)}1"])  # default 01
    if str(timestamp) == '?' and "DAOO" in archive_name:
        # Juliana's recommendation for these specific spreadsheets
        timestamp = "09 Nov 2024"
        _logger.warning(f"Using change date of {timestamp}")

    return change_date, timestamp


def get_url_and_parent_title(ws, wiki_spreadsheet, archive_unit_name, archive_cyrillic_unit_name, import_message = ""):
    sheet_title = ws.title
    row = 3
    source_col = find_header_in_row(ws, row, "B", "Z", SRC_HDR)
    daho_fund_list = False
    if source_col is None:
        # try SRC_NO_COLON_HDR
        source_col = find_header_in_row(ws, row, "B", "Z", SRC_NO_COLON_HDR)
        if source_col is None:
            # non-standard spreadsheet 'DAHO'
            daho_fund_list = True
            row = 4
            source_col = ord('A')
        else:
            cell_address = f"{chr(source_col)}{row}"  # A4
            mess = ws[cell_address].value.strip()
            import_message = add_to_message(import_message,
                                            mess[:len(mess) - 1])  # deleting the confusing colon in the end

    cell_address = f"{chr(source_col + 1)}{row}"  # default D3
    parent_title_cell = ws[cell_address]
    url, import_message = consistent_link(parent_title_cell, cell_address, archive_unit_name,
                                          sheet_title, wiki_spreadsheet, import_message)
    if daho_fund_list:
        # additional links
        cell_address = f"{chr(source_col)}{row}"  # A4
        descr_cell = ws[cell_address]
        import_message = add_to_message(import_message, f"The main link is marked as {descr_cell.value.strip()}")
        cell_address = f"{chr(source_col)}{row + 1}"  # A5
        descr_cell = ws[cell_address]
        cell_address = f"{chr(source_col + 1)}{row + 1}"  # B5
        link_cell = ws[cell_address]
        import_message = add_to_message(import_message, f"there is also a {descr_cell.value.strip()} link "
                                                        f"{unquote(link_cell.hyperlink.target.strip())}")
        descr_cell = ws["C3"]
        link_cell = ws["D3"]
        import_message = add_to_message(import_message, f", a {descr_cell.value.strip()} link "
                                                        f"{unquote(link_cell.hyperlink.target.strip())}")
        descr_cell = ws["C4"]
        link_cell = ws["D4"]
        import_message = add_to_message(import_message, f", a {descr_cell.value.strip()} link "
                                                        f"{unquote(link_cell.hyperlink.target.strip())}")
        descr_cell = ws["C3"]
        link_cell = ws["D3"]
        import_message = add_to_message(import_message, f", and a {descr_cell.value.strip()} link "
                                                        f"{link_cell.value}")

    if wiki_spreadsheet:
        title, _ = get_page_title_from_link(parent_title_cell, wiki_spreadsheet,
                                                      archive_cyrillic_unit_name, archive_unit_name)
        if (url and "wiki" in url and parent_title_cell.hyperlink
                and url != unquote(parent_title_cell.hyperlink.target.strip())):
            # consistent_link replaced an apparently wrong link with the cell's
            # contents: take the title from the url it chose, or every case on
            # the sheet gets the title (and label) of the page the bad link names
            title = url_to_title(url)
    else:
        title = archive_cyrillic_unit_name
    latin_title = archive_unit_name

    if import_message != "":
        _logger.warning(import_message)

    #comments can be either in cell I2 or I3
    comments = get_cell_value(ws["I2"])
    if not comments:
        comments = get_cell_value(ws["I3"])

    return title, latin_title, url, import_message, comments


def to_positive_int_str(s: str) -> str:
    """
    If input converts to positive integer (>0), returns str(int).
    Otherwise, returns original input unchanged.
    Handles "11.0" → "11", rejects "0", negatives, non-numbers.
    """
    stripped = s.strip()
    if not stripped:
        return s
    try:
        num = float(stripped)
        if num.is_integer() and num > 0:
            return str(int(num))
        else:
            return s
    except ValueError:
        return s


def archive_name_to_cyrillic(latin_name: str) -> str:
    match latin_name:
        case "CDIAK":
            return "ЦДІАК"
        case "DACHVO":
            return "ДАЧВО"
        case "DADO":
            return "ДАДО"
        case "DAHEO-D":
            return "ДАХЕО-Д"
        case "DAHEO-P":
            return "ДАХЕО-П"
        case "DAHEO-R":
            return "ДАХЕО-Р"
        case "DAHO":
            return "ДАХО"
        case "DAK":
            return "ДАК"
        case "DAMO-A":
            return "ДАМО-А"
        case "DAMO-D":
            return "ДАМО-Д"
        case "DAMO-Soviet":
            return "ДАМО"
        case "DAOO":
            return "ДАОО"
        case "DAOO-R":
            return "ДАОО-Р"
        case "DAVO":
            return "ДАВО"
        case "TSDAHOU":
            return "ЦДАГОУ"
        case "TSDAVO":
            return "ЦДАВО"
        case _:
            message = f"No Cyrillic equivalent for archive name {latin_name}"
            _logger.error(message)
            raise ValueError(message)


def is_totals_row(num_cell, label_cell) -> bool:
    """The row that ends a fund/opus/case list: its count is a formula such as
    =ROWS(A8), which a workbook opened with data_only=True reads as the cached
    number, so the "#... listed" label beside it is the reliable marker."""
    if str(num_cell.value).startswith("="):
        return True
    label = label_cell.value if label_cell is not None else None
    return isinstance(label, str) and label.strip().startswith("#")


_TRAILING_LETTERS_RE = re.compile(r"^(.*\d)([^\d/]+)$")


def title_from_transliterated_link(title: str, page_url: str) -> tuple[str, str]:
    """(page title, import note) for a row whose page link and case number cell
    may spell the same page differently. Spreadsheets often type the case
    number's letter suffix in Latin while the link, and the wiki page, use
    Cyrillic: transliterated (177a for 177а, 13zh for 13ж), or by position in
    the alphabet (1c for 1в). The link's spelling wins when it transliterates
    to the same string (no note), or when only the letters after the last
    digit differ (noted, since that could also be a row linking a sibling
    case). Otherwise title is kept."""
    link_title = url_to_title(page_url) if page_url else ""
    if not link_title or link_title == title:
        return title, ""
    if cyrillic_to_latin(link_title) == cyrillic_to_latin(title):
        return link_title, ""
    cell_match, link_match = _TRAILING_LETTERS_RE.match(title), _TRAILING_LETTERS_RE.match(link_title)
    if cell_match and link_match and cell_match.group(1) == link_match.group(1):
        return link_title, f"case number {title.rsplit('/', 1)[-1]} taken as {link_title.rsplit('/', 1)[-1]} from its link"
    return title, ""


def cyrillic_to_latin(s: str) -> str:
    """
    Converts Ukrainian/Russian Cyrillic letters to Latin equivalents.
    Leaves digits, hyphens, punctuation unchanged.
    """
    result = []
    for char in s:
        result.append(UKR_TO_LAT.get(char, char))  # Keep non-Cyrillic chars unchanged

    return ''.join(result)


def title_cell_val_identical(title: str, cell_val: str, num_parts: int, inconsistent_parts: bool) -> tuple[bool, str]:
    """Returns everything after the last '/' or original string if no slash."""
    title_after_last_slash = title.rsplit('/', 1)[-1] if '/' in title else title
    title_after_last_slash = cyrillic_to_latin(title_after_last_slash)
    cell_val_posit_int_cyr = to_positive_int_str(cell_val)
    cell_val_posit_int_lat = cyrillic_to_latin(cell_val_posit_int_cyr)
    identical = title_after_last_slash == cell_val_posit_int_lat
    if not identical:
        # try deleting the trailing non-digits
        identical = re.sub(r'\D*$', '', title_after_last_slash) == re.sub(r'\D*$', '', cell_val_posit_int_lat)
    if not identical and num_parts == 3:
        #maybe it is of format fund-opus-case
        parts = cell_val.split('-')
        all_parts_found = True
        for part in parts:
            if -1 == title.find(part):
                all_parts_found = False
                break
        if all_parts_found:
            identical = True

    modified_title = title
    if not identical and not inconsistent_parts:
        modified_title = title.rsplit('/', 1)[0] + "/" + cell_val_posit_int_cyr if '/' in title \
            else cell_val_posit_int_cyr
    return identical, modified_title


def remove_first_hyphen_letter(text: str) -> str:
    first_hyphen = text.find("-")
    first_slash = text.find("/")

    # If there is a slash and it appears before the first hyphen, return original
    if first_slash != -1 and first_slash < first_hyphen:
        return text

    # Look for a hyphen followed by a letter, then a slash or hyphen
    match = re.search(r"-[a-zA-Z](?=[/-])", text)

    # Modify only if the match is at the very first hyphen
    if match and match.start() == first_hyphen:
        return text[: match.start()] + text[match.end() :]

    return text


def general_page_label(latin_title, cyrillic_title, wiki_spreadsheet):
    if wiki_spreadsheet:
        return page_label(cyrillic_title)
    else:
        return remove_first_hyphen_letter(latin_title)


def check_url_sanity(additional_column: bool, url: str, import_message: str, wiki_spreadsheet, necessary_parts,
                     case_title: str, sheet_title: str, cell_address) -> str:
    if additional_column or irregular_url(url):
        # URLs in some domains do not contain fond number etc
        return import_message

    mess = ""
    if wiki_spreadsheet:
        sequence = ""
        for part_idx, part in enumerate(necessary_parts):
            if part:
                if part_idx == len(necessary_parts) - 1:
                    # CDIAK-wiki-20260921.xlsx tab fund 127 includes opuses like '1020/ vol.3' -
                    # we ignore the part after slash
                    part = part.split("/", 1)[0]
                    # we also ignore the -T* part (for volumes)
                    part = part.split('-T', 1)[0]
                sequence = f"{sequence}/{part}"
        sequence = re.sub(r'^\D*', '', sequence)
        if not string_contains_part(url, sequence, wiki_spreadsheet) and not case_title in url:
            mess = (f"url {url} in cell {cell_address} in worksheet '{sheet_title}'"
                    f" was supposed to include '{sequence}'")

    if mess != "":
        _logger.warning(mess)
        import_message = add_to_message(import_message, mess)

    return import_message


LANGUAGE_ALIASES = {
    "Russ": "Russian",
    "Ukranian": "Ukrainian",
}

def get_language(ws, cell_address, import_message):
    language = get_cell_value(ws[cell_address], False)
    if language:
        if language.lower() == "various":
            language = None
            import_message = add_to_message(import_message, f"{import_message}; languages marked as {language}")
        else:
            parts = re.split(r"[/;,& ]+", language)
            # spreadsheet abbreviations and misspellings -> Documents.language options
            language = [LANGUAGE_ALIASES.get(s, s) for s in parts]
            _logger.info(f"Found language {language}")
    else:
        language = None
    return language, import_message

def normalize_availability_value(val: str) -> str | None:
    if "no link" == val:
        val = "unlinked"
    return val or None  # a blank cell is no value, not "" (an invalid select value)

def count_fund_opus_attributes(sheet, end_col):
    """Fund name and opus name appear in the first row,
    typically but not always in cells G1 and H1. We count the number of nonempty cells.
    For archive, there would be none, for fund - one, anf for opus - two."""
    start_col = "D"
    row = 1
    start_ord = ord(start_col)
    num_nonempty_cells = 0
    fund_opus_attributes = []
    for i in range(start_ord, end_col):
        cell_addr = f"{chr(i)}{row}"
        contents = get_cell_value(sheet[cell_addr])
        if contents is not None and any(ch.isdigit() for ch in contents):
            #in DAHO-D-wiki-20260324.xlsx sheet "DAHO D wiki fund list" we have text
            # "to be updated when BirdDog not adding incorrect links"
            num_nonempty_cells += 1
            fund_opus_attributes.append(contents)
    return num_nonempty_cells, fund_opus_attributes


def sheet_contains_volumes(ws):
    #the header row can be 5, 6 or 7
    headers = [FIRST_FUND_HDR]
    case_num_col = "A"
    hdr_row, _ = find_header_in_col(ws, START_HDR_ROW, END_HDR_ROW, case_num_col, headers)
    if hdr_row is None:
        case_num_col = chr(ord(case_num_col) + 1)
        hdr_row, _ = find_header_in_col(ws, START_HDR_ROW, END_HDR_ROW, case_num_col, headers)
        if hdr_row is None:
            # in DAHMO-R-wiki-20260415.xlsx sheet DAHMO R-6193-12 summary the headers are "Case #, link" in column A
            # and then "Availability" in column D
            headers = [AVAILABILITY_HDR]
            hdr_row, _ = find_header_in_col(ws, START_HDR_ROW, END_HDR_ROW, chr(ord(case_num_col) + 2), headers)
            if hdr_row is None:
                return False, case_num_col, 0

    return True, case_num_col, hdr_row


def case_like_headers_in_row(ws, import_message, header_must_appear):
    #the header row can be 5, 6 or 7
    headers = [FIRST_OPUS_HDR1, FIRST_OPUS_HDR2, FIRST_OPUS_HDR3, FIRST_OPUS_HDR4, FIRST_OPUS_HDR5]
    case_num_col = "A"
    hdr_row, header_found = find_header_in_col(ws, START_HDR_ROW, END_HDR_ROW, case_num_col, headers)
    possible_hyphen_in_case_num = False
    old_numbering_column = "A"
    case_amount_column = case_num_col
    contains_volumes, _, _ = sheet_contains_volumes(ws)
    if contains_volumes:
        message = f"Sheet {ws.title} contains volumes"
        import_message = add_to_message(import_message, message)
        _logger.info(message)
    additional_column = False
    if hdr_row is None:
        # in CDIAK-wiki-20260510.xlsx sheet "CDIAK 1600-1" this header cell is empty,
        # so let us try the second header
        second_num_col = "B"
        hdr_row, header_found = find_header_in_col(ws, START_HDR_ROW, END_HDR_ROW, second_num_col, [SECOND_OPUS_HDR])
    if hdr_row is None:
        case_num_col = chr(ord(case_num_col) + 1)
        case_amount_column = case_num_col
        hdr_row, header_found = find_header_in_col(ws, START_HDR_ROW, END_HDR_ROW, case_num_col, headers)
        if hdr_row is None:
            #could it be a sheet with volumes and not cases?
            contains_volumes, case_num_col, hdr_row = sheet_contains_volumes(ws)
            if not contains_volumes and header_must_appear:
                raise ValueError(f"No '{FIRST_OPUS_HDR1}' header found in sheet {ws.title}")
    elif header_found == FIRST_OPUS_HDR1:
        # in DAHMO-R-wiki-20260415.xlsx sheet DAHMO R-6193-12 summary the headers are "Case #, link" in column A
        # and then "Availability" in column D
        headers = [AVAILABILITY_HDR]
        availability_hdr_row, _ = find_header_in_col(ws, START_HDR_ROW, END_HDR_ROW, chr(ord(case_num_col) + 3),
                                                     headers)
        if availability_hdr_row is not None:
            contains_volumes = True

    if header_found == FIRST_OPUS_HDR4:
        possible_hyphen_in_case_num = True
        old_numbering_column = chr(ord(case_num_col) - 1)
        case_amount_column = old_numbering_column
        message = "New case numbering"
        import_message = add_to_message(import_message, message)
        _logger.warning(message)

    if header_found == FIRST_OPUS_HDR3:
        #in DAHMO-R-wiki-20260415.xlsx sheet R-6193-12 cases 5341-10422 there is an extra column "Other case #"
        cell_addr = f"{"B"}{hdr_row}"
        contents = get_cell_value(ws[cell_addr], True)
        if SECOND_VOLUME_HDR == contents:
            additional_column = True

    return (possible_hyphen_in_case_num, case_amount_column, case_num_col, hdr_row, import_message,
            old_numbering_column, contains_volumes, additional_column, header_found)


def opus_like_sheet(ws):
    (_, _, _, _, _, _, _, _, header_found) = case_like_headers_in_row(ws, '', False)
    return header_found == FIRST_OPUS_HDR1


def add_opus_page(page_table, ws, r, title, url, label, change_date, timestamp, source_type,
    parent_name, parent_url, level, availability, import_message, anomaly: bool,
    anomaly_comment: str | None, wiki_spreadsheet: bool):
    
    import_message, doc_links = get_doc_links(ws, f"B{r}", import_message, url, wiki_spreadsheet)
    add_page(
        {
            "title": title,
            "url": url,
            "label": label,
            "root_label": get_root_label(label),
            "seq_label": sequential_page_label(label),
            "level": level,
            "change_date": change_date,
            "reference_date": timestamp,
            "description": get_cell_value(ws[f"B{r}"]),
            "years": get_cell_value(ws[f"C{r}"]),
            "availability": availability,
            "doc_links": doc_links,
            "source_type": source_type,
            "parent": parent_name,
            "parent_url": parent_url,
            "comments": get_cell_value(ws[f"O{r}"]),
            "import_message": import_message,
            "anomaly": anomaly,
            "anomaly_comment": anomaly_comment,
        },
        page_table,
    )


def add_fund_page_if_necessary(ws, wiki_spreadsheet, archive_title, archive_url, title, latin_title, url,
                               source_type, r, page_table, change_date, timestamp):
    """ We only add linked pages."""
    availability = normalize_availability_value(get_cell_value(ws[f"D{r}"]))

    if availability != 'linked' and not url:
        # we do not add such pages
        _logger.info(f"No link in sheet='{ws.title}', fund {title} - skipping")
        return

    comments = get_cell_value(ws[f"O{r}"])
    label = general_page_label(latin_title, title, wiki_spreadsheet)
    import_message, doc_links = get_doc_links(ws, f"B{r}", "", url, wiki_spreadsheet)
    anomaly, anomaly_comment = check_colour(ws, r, "A", "O")

    add_page(
        {
            "title": title,
            "url": url,
            "label": label,
            "root_label": get_root_label(label),
            "seq_label": sequential_page_label(label),
            "level": "fond",
            "change_date": change_date,
            "reference_date": timestamp,
            "description": get_cell_value(ws[f"B{r}"]),
            "years": get_cell_value(ws[f"C{r}"]),
            "availability": availability,
            "doc_links": doc_links,
            "source_type": source_type,
            "import_message": import_message,
            "parent": archive_title,
            "parent_url": archive_url,
            "comments": comments,
            "anomaly": anomaly,
            "anomaly_comment": anomaly_comment,
        },
        page_table,
    )


def process_archive_sheet(ws, wiki_spreadsheet, archive_latin_name, archive_cyrillic_name,
                          change_date_col, ref_date_col, page_table=None):
    very_first_sheet = False
    if not page_table:
        very_first_sheet = True
        page_table = []
    archive_name, _, archive_url, import_message, comments = get_url_and_parent_title(ws, wiki_spreadsheet,
                                                                            archive_latin_name, archive_cyrillic_name)
    if wiki_spreadsheet:
        # in DASO-R we have URLs like https://uk.wikisource.org/wiki/Архів:ДАСО/Р/5001–6000
        archive_cyrillic_name = strip_trailing_pattern(archive_name)
    source_type = get_source_type(ws)
    change_date, timestamp = get_dates(ws, archive_name, change_date_col, ref_date_col)
    label = general_page_label(archive_latin_name, archive_name, wiki_spreadsheet)
    import_message, doc_links = get_cell_link_or_str(ws, "B4", import_message)
    level = "archive"
    if not very_first_sheet and opus_like_sheet(ws):
        level = "opus"
        import_message = add_to_message(import_message, f"sheet '{ws.title}' describes an opus not an archive")

    add_page({
        "title": archive_name,
        "url": archive_url,
        "label": label,
        "root_label": get_root_label(label),
        "seq_label": sequential_page_label(label),
        "level": level,
        "description": get_cell_value(ws["A2"]),
        "availability": "linked",
        "change_date": change_date,
        "reference_date": timestamp,
        "doc_links": doc_links,
        "source_type": source_type,
        "import_message": import_message,
        "parent": "",
        "parent_url": "",
        "comments": comments,
    }, page_table)

    fund_dictionary = {}

    for r in range(7, ws.max_row + 1):
        fund_num_cell_addr = f"A{r}"
        fund_num_cell = ws[fund_num_cell_addr]
        fund_descr_cell = ws[f"B{r}"]
        if is_totals_row(fund_num_cell, fund_descr_cell):
            break
        fund_ids, url, in_first_cell = parse_cell_integers(fund_num_cell, fund_descr_cell, archive_latin_name)
        lower_level = log_strange_parsing_result(ws, r, fund_num_cell, fund_ids, url, wiki_spreadsheet, level)
        cell_to_use = fund_num_cell
        if not in_first_cell:
            cell_to_use = fund_descr_cell
        num_results = len(fund_ids)
        match num_results:
            case 0:
                # probably some text in the A column, like "General page content" -
                # we skip such lines
                continue
            case 1:
                # regular fund number
                title, latin_title = get_page_title_from_link(cell_to_use, wiki_spreadsheet,
                                                              archive_name, archive_latin_name)
                if "archive" == level:
                    add_fund_page_if_necessary(ws, wiki_spreadsheet, archive_name, archive_url, title,
                                           latin_title, url, source_type, r, page_table, change_date, timestamp)
                    
                    correct_format, fund_idx = verify_fond_format(fund_ids[0])
                    if correct_format:
                        fund_dictionary[fund_idx] = url
                else:
                    curr_source_type, label = get_label_source_type(latin_title, source_type, title, wiki_spreadsheet)
                    language, import_message = get_language(ws, f"O{r}", import_message)
                    case_name = normalize_to_int_str(str(fund_num_cell.value))
                    add_case_page(False, False, case_name, fund_num_cell_addr,
                        "A", change_date, ord("G"), import_message, curr_source_type, '',
                        label, lower_level, '', archive_name, archive_url,
                        page_table, r, url, timestamp, title, wiki_spreadsheet, ws, language)
            case _:
                for fund_id in fund_ids:
                    title = f"{archive_cyrillic_name}/{fund_id}"
                    latin_title = f"{archive_name}/{fund_id}"
                    add_fund_page_if_necessary(ws, wiki_spreadsheet, archive_name, archive_url, title,
                                               latin_title, url, source_type, r, page_table, change_date, timestamp)

    return page_table, archive_cyrillic_name, archive_url, fund_dictionary


def process_fund_sheet(ws, wiki_spreadsheet, archive_url, archive_name, fund_id, fund_cyrillic_name,
                       change_date_col, ref_date_col, page_table=None):
    fund_name = f"{archive_name}/{fund_id}"
    if not page_table:
        page_table = []
    parent_name, parent_latin_name, fund_url, import_message, comments = get_url_and_parent_title(ws, wiki_spreadsheet,
                                                                                        fund_name, fund_cyrillic_name)
    source_type = get_source_type(ws)
    change_date, timestamp = get_dates(ws, fund_name, change_date_col, ref_date_col)
    label = general_page_label(parent_latin_name, parent_name, wiki_spreadsheet)
    import_message, doc_links = get_cell_link_or_str(ws, "B4", import_message)

    add_page(
        {
            "title": parent_name,
            "url": fund_url,
            "label": label,
            "root_label": get_root_label(label),
            "seq_label": sequential_page_label(label),
            "level": "fond",
            "description": get_cell_value(ws["A2"]),
            "availability": "linked",
            "change_date": change_date,
            "reference_date": timestamp,
            "doc_links": doc_links,
            "source_type": source_type,
            "import_message": import_message,
            "parent": parent_title_no_ns(
                parent_name, wiki_spreadsheet, fund_cyrillic_name
            ),
            "parent_url": archive_url,
            "comments": comments,
        },
        page_table
    )

    #the header row can be 5, 6 or 7
    hdr_row, _ = find_header_in_col(ws, START_HDR_ROW, END_HDR_ROW, "A", [FIRST_FUND_HDR])
    if hdr_row is None:
        raise ValueError(f"No '{FIRST_FUND_HDR}' header found in sheet {parent_name}")

    for r in range(hdr_row + 1, ws.max_row + 1):
        opus_num_cell_addr = f"A{r}"
        opus_num_cell = ws[opus_num_cell_addr]
        opus_descr_cell = ws[f"B{r}"]
        if is_totals_row(opus_num_cell, opus_descr_cell):
            break
        if opus_num_cell.value:
            curr_import_message = ""
            availability = "linked"  #default
            raw_url, in_first_cell = get_url_from_2_cells(opus_num_cell, opus_descr_cell)
            if raw_url == "":
                # no link found - cannot proceed
                _logger.warning(f"No link in sheet='{ws.title}', opus {get_cell_value(opus_num_cell)} - skipping")
                continue
            if raw_url == fund_url:
                _logger.warning(f"Opus {get_cell_value(opus_num_cell)} has the same link as the fund {parent_name} - skipping")
                continue

            cell_to_use = opus_num_cell
            if not in_first_cell:
                cell_to_use = opus_descr_cell
                availability = "unlinked"
                _logger.warning(f"Opus {get_cell_value(opus_num_cell)} in sheet='{ws.title}', "
                                f"row={r} has no page but has a document")
                curr_import_message = DOC_WITHOUT_PAGE_MSG
            title, latin_title = get_page_title_from_link(cell_to_use, wiki_spreadsheet, fund_cyrillic_name, fund_name)
            if not title:
                _logger.warning(f"cannot determine page title: sheet='{ws.title}', row={r}  - skipping")
                continue

            necessary_parts = [fund_id, normalize_to_int_str(str(opus_num_cell.value))]
            curr_import_message = check_url_sanity(False, raw_url, curr_import_message, wiki_spreadsheet,
                necessary_parts, title, ws.title, opus_num_cell_addr)
            label = general_page_label(latin_title, title, wiki_spreadsheet)
            anomaly, anomaly_comment = check_colour(ws, r, 'A', 'O')
            add_opus_page(page_table, ws, r, title, raw_url, label, change_date, timestamp, source_type, parent_name,
                fund_url, "opus", availability, curr_import_message, anomaly, anomaly_comment, wiki_spreadsheet)
    return page_table, fund_url


def process_opus_sheet(ws, wiki_spreadsheet, fund_and_opus_name, fund_and_opus_cyrillic_name, fund_name, opus_name,
                       fund_url, change_date_col, ref_date_col, import_message = "", page_table=None):
    if not page_table:
        page_table = []
    opus_title, opus_latin_title, opus_url, import_message, comments = get_url_and_parent_title(ws, wiki_spreadsheet,
        fund_and_opus_name, fund_and_opus_cyrillic_name, import_message)
    label = general_page_label(opus_latin_title, opus_title, wiki_spreadsheet)
    source_type = get_source_type(ws)
    change_date, timestamp = get_dates(ws, fund_and_opus_name, change_date_col, ref_date_col)
    curr_parent_title = opus_title
    try:
        curr_parent_title = parent_title_no_ns(opus_title, wiki_spreadsheet, fund_and_opus_cyrillic_name)
    except ValueError as err:
        if "Unrecognized archive root" in str(err):
            source_type = "other"

    (possible_hyphen_in_case_num, case_amount_column, case_num_col, hdr_row, import_message,
     old_numbering_column, contains_volumes, additional_column, _) = case_like_headers_in_row(ws, import_message, True)

    #there are sometimes columns inserted between "process" and "Comments",
    #so we need to find the exact position of the latter one
    comments_col = find_header_in_row(ws, hdr_row, "G", "Z", COMMENTS_HDR)
    if comments_col is None:
        raise ValueError(f"No 'Comments' column found in sheet {opus_title}")
    description = get_cell_value(ws["A2"])
    import_message, doc_links = get_cell_link_or_str(ws, "B4", import_message)

    # DAHEO-R-archive may not have a separate URL for the opus.
    skip_opus_page = False
    if opus_url == fund_url:
        if len(doc_links) == 1 and doc_links[0]:
            # using the opus document link instead
            mess = (f"Opus {fund_and_opus_name} has link {opus_url} identical to the parent fund, "
                    f"using the opus document link {doc_links[0]} instead")
            import_message = add_to_message(import_message, mess)
        else:
            _logger.warning(f"Opus {fund_and_opus_name} has link {opus_url} identical to the parent fund - skipping")
            skip_opus_page = True

    if not skip_opus_page:
        add_page(
        {
            "title": opus_title,
            "url": opus_url,
            "label": label,
            "root_label": get_root_label(label),
            "seq_label": sequential_page_label(label),
            "level": "opus",
            "description": description,
            "availability": "linked",
            "change_date": change_date,
            "reference_date": timestamp,
            "doc_links": doc_links,
            "parent": curr_parent_title,
            "parent_url": fund_url,
            "source_type": source_type,
            "import_message": import_message,
            "comments": comments,
            },
            page_table
        )

    usual_case_number_found = False
    case_number_dict: dict[str, int] = {}
    for r in range(hdr_row + 1, ws.max_row + 1):
        case_num_cell_addr = f"{case_num_col}{r}"
        case_num_cell = ws[case_num_cell_addr]
        case_descr_cell_addr = f"{chr(ord(case_num_col) + 1)}{r}"
        case_descr_cell = ws[case_descr_cell_addr]
        case_amount_cell = ws[f"{case_amount_column}{r}"]
        if is_totals_row(case_amount_cell, ws[f"B{r}"]):
            break
        curr_import_message = ""
        ignore_parts = usual_case_number_found and not possible_hyphen_in_case_num
        if fund_and_opus_name == "DAHMO-K" and case_num_cell.value == "ELAU site":
            # there are no case numbers in DAHMO-K-wiki-20250820.xlsx
            case_number_series = [""]
            num_parts = 1
            inconsistent_parts = False
        else:
            case_number_series, num_parts, inconsistent_parts = is_series_of_case_numbers(str(case_num_cell.value),
                                                                                      ignore_parts)
            # in DAZHO-D-wiki there is a text "Business Department, Table 1" recognized as a number series,
            # so we also check that the neighbour cell is empty
            case_number_series = case_number_series and str(case_descr_cell_addr)

        if not case_number_series:
            if possible_hyphen_in_case_num:
                curr_import_message = "Old case numbering"
                case_num_cell = ws[f"{old_numbering_column}{r}"]
                case_number_series, num_parts, inconsistent_parts = is_series_of_case_numbers(str(case_num_cell.value),
                                                                                              ignore_parts)
            if not case_number_series:
                # sometimes there is some text in the A column, like "INFORMATION AND INSTRUCTIONAL DEPARTMENT" -
                # we skip such lines
                continue
        level = "volume" if contains_volumes or num_parts == 2 else "case"
        if num_parts == 1:
            usual_case_number_found = True

        raw_url, in_first_cell = get_url_from_2_cells(case_num_cell, case_descr_cell)
        # no link in the case number cell nor in the description cell: the row
        # is still imported, keyed by the case page url built from its title
        no_link_row = raw_url == ""
        cell_addr_for_msg = case_num_cell_addr
        if not no_link_row and not in_first_cell and case_amount_column != case_num_col:
            case_amount_cell = ws[f"{case_amount_column}{r}"]
            if case_amount_cell.hyperlink is not None:
                #CDIAK-wiki-20260409.xlsx sheet CDIAK 1164-1 contains old and new case numbering and the case link
                # may be in both columns
                hyperlink = case_amount_cell.hyperlink
                raw_url = unquote(hyperlink.target.strip())
                in_first_cell = True
        if not in_first_cell and not no_link_row:
            cell_addr_for_msg = case_descr_cell_addr
            if additional_column:
                curr_import_message = "Other case numbering"
            else:
                curr_import_message = "Document without a page"

        if case_num_cell.value:
            if case_num_cell.hyperlink and case_num_cell.hyperlink.target.strip() == case_num_cell.value:
                _logger.warning(f"Apparently cells in row {r} are empty but have link {case_num_cell.value} - skipping")
                continue

            latin_title, title = get_case_title(curr_parent_title, opus_name, case_num_cell, wiki_spreadsheet,
                                                possible_hyphen_in_case_num, opus_latin_title, opus_title)
            if title is None:
                # If it is a comment, like "Index files linked at top of page" - skip this line
                continue
            if in_first_cell:
                # the cell may type the case letter in Latin (177a) for the page's Cyrillic 177а
                title, note = title_from_transliterated_link(title, raw_url)
                if note:
                    curr_import_message = add_to_message(curr_import_message, note)

            curr_source_type, label = get_label_source_type(latin_title, source_type, title, wiki_spreadsheet)

            #title sanity check
            identical, modified_title = title_cell_val_identical(title, str(case_num_cell.value).strip(),
                                                                 num_parts, inconsistent_parts)
            if not identical:
                case_id = get_case_id(case_num_cell.value)
                new_message = f"{level} {case_id} links to {title}"
                curr_import_message = add_to_message(curr_import_message, new_message)

                if not possible_hyphen_in_case_num and level == "case":
                    title = modified_title
                _logger.warning(f"{curr_import_message}")

            if no_link_row:
                raw_url, curr_import_message = page_url_for_no_link_row(title, cell_addr_for_msg, ws.title,
                                                                        curr_import_message)
                _logger.warning(f"No link in row {r}, sheet '{ws.title}': {curr_import_message}")
            elif wiki_spreadsheet and level == "case" and not in_first_cell and not additional_column:
                raw_url, curr_import_message = page_url_for_file_only_row(title, raw_url, curr_import_message)

            if level == "volume":
                if possible_hyphen_in_case_num:
                    availability = normalize_availability_value(get_cell_value(ws[f"D{r}"]))
                else:
                    availability = "linked"
                if "" == curr_import_message:
                    curr_import_message = f"Volume in {title}"
                    _logger.warning(curr_import_message)
                add_opus_page(page_table, ws, r, title, raw_url, label, change_date, timestamp,
                    source_type, opus_title, fund_url, level, availability, curr_import_message,
                    False, None, wiki_spreadsheet)
            else:
                language, curr_import_message = get_language(ws,
                    f"{chr(comments_col + 8)}{r}", curr_import_message)
                case_name = normalize_to_int_str(str(case_num_cell.value))
                if case_name in case_number_dict:
                    prev_row = case_number_dict[case_name]
                    mess = f"Rows {prev_row} and {r} in sheet {ws.title} describe the same case {case_name}"
                    _logger.warning(mess)
                    curr_import_message = add_to_message(curr_import_message, mess)
                else:
                    case_number_dict[case_name] = r

                add_case_page(additional_column, possible_hyphen_in_case_num,
                    case_name, cell_addr_for_msg, case_num_col, change_date,
                    comments_col, curr_import_message, curr_source_type, fund_name, label, level, opus_name,
                    opus_title, opus_url, page_table, r, raw_url, timestamp, title, wiki_spreadsheet, ws, language)

    return page_table


def get_label_source_type(latin_title, source_type, title, wiki_spreadsheet):
    curr_source_type = source_type
    label = general_page_label(latin_title, title, wiki_spreadsheet)
    if label is None:
        curr_source_type = "other"
        label = latin_title
    return curr_source_type, label


def normalize_doc_type(doc_type: str | None) -> str | None:
    if "M" == doc_type:
        # "M" is obsolete
        doc_type = "V"
    return doc_type

def page_url_for_file_only_row(title: str, file_url: str, import_message: str) -> tuple[str, str]:
    """Return (page url, import message) for a case row whose only link is the
    file in the description cell ("Document without a page").

    The page gets the case page's own url (the page may not exist yet), not the
    file's: Pages are keyed by url, so a page stored under the file url is not
    found once the wiki has the case page, and the updater creates a second page
    with the same label. The file link stays the page's document (add_case_page
    reads it from the description cell)."""
    case_url = page_url_from_title(title)
    if case_url == file_url:
        return file_url, import_message
    return case_url, add_to_message(import_message, f"page url set to {case_url}, file link {file_url}")


NO_LINK_ROW_MSG = "no link in the case row"


def page_url_for_no_link_row(title: str, cell_addr: str, sheet_title: str,
                             import_message: str) -> tuple[str, str]:
    """Return (page url, import message) for a case row with no link at all,
    neither in the case number cell nor in the description cell (e.g. DAHEO-R
    archive rows whose PDF is to be combined from links typed in Comments).

    The page gets the url of its title, as a red link: the page may not exist,
    and so a self-link record of the row's curated values is red too."""
    page_url = page_url_from_title(title)
    mess = f"{NO_LINK_ROW_MSG} (cell '{cell_addr}', sheet '{sheet_title}'); page url built from the title"
    return f"{page_url}?{RED_SUBSTRING}", add_to_message(import_message, mess)


def verify_filename_in_label(filename: str, label: str) -> bool:
    """
    Extracts the integers from the last three hyphen-separated segments of `filename`
    and the last three slash-separated segments of `label` (stripping any non-digit
    prefixes or suffixes), and verifies that they match in exact order.

    Args:
        filename: A hyphen-separated string (e.g., 'DACHKO-v1-a1b-16x').
        label: A slash-separated string (e.g., 'DACHKO/p1/s1/item16').

    Returns:
        True if both strings have at least three segments and their last three
        extracted integers match in exact order; False otherwise.
        If there is a hyphen in label, we do not perform the test.
    """
    if "-" in label:
        return True

    file_parts = filename.split('-')[-3:]
    label_parts = label.split('/')[-3:]

    if len(file_parts) < 3 or len(label_parts) < 3:
        return False

    for f_part, l_part in zip(file_parts, label_parts):
        f_match = re.search(r'\d+', f_part)
        l_match = re.search(r'\d+', l_part)

        if not f_match or not l_match:
            return False

        if f_match.group(0) != l_match.group(0):
            return False

    return True

def add_case_page(additional_column: bool, possible_hyphen_in_case_num: bool,
                  case_name: str, case_num_cell_addr: str, case_num_col: str,
                  change_date: str | None, comments_col: int,
                  curr_import_message: Literal['', 'Document without a page', 'Old case numbering', 'Other case numbering'] | Any,
                  curr_source_type, fund_name, label: str | Any, level, opus_name,
                  opus_title: str | None | Any, opus_url: str, page_table: list, r: int, raw_url: str,
                  timestamp: str | None, title, wiki_spreadsheet, ws, language):
    necessary_parts = [fund_name, opus_name, case_name]
    curr_import_message = check_url_sanity(additional_column or possible_hyphen_in_case_num, raw_url,
        curr_import_message, wiki_spreadsheet, necessary_parts, title, ws.title, case_num_cell_addr)

    comments_cell_addr          = f"{chr(comments_col    )}{r}"  # default f"G{r}"
    file_name_cell_addr1        = f"{chr(comments_col + 1)}{r}"  # default f"H{r}"
    processor_cell_addr1        = f"{chr(comments_col + 2)}{r}"  # default f"I{r}"
    pages_processed_cell_addr1  = f"{chr(comments_col + 3)}{r}"  # default f"J{r}"
    file_name_cell_addr2        = f"{chr(comments_col + 4)}{r}"  # default f"K{r}"
    processor_cell_addr2        = f"{chr(comments_col + 5)}{r}"  # default f"L{r}"
    pages_processed_cell_addr2  = f"{chr(comments_col + 6)}{r}"  # default f"M{r}"
    when_transcribed_cell_addr  = f"{chr(comments_col + 7)}{r}"  # default f"N{r}"

    description_col_offs = DESCRIPTION_COL_OFFS
    years_col_offs = YEARS_COL_OFFS
    doc_type_col_offs = DOC_TYPE_COL_OFFS
    content_code_col_offs = CONTENT_CODE_COL_OFFS
    process_code_col_offs = PROCESS_CODE_COL_OFFS
    if additional_column:
        description_col_offs = description_col_offs + 1
        years_col_offs = years_col_offs + 1
        doc_type_col_offs = doc_type_col_offs + 1
        content_code_col_offs = content_code_col_offs + 1
        process_code_col_offs = process_code_col_offs + 1

    filename_parts = []
    for filename_cell_addr in (file_name_cell_addr1, file_name_cell_addr2):
        filename_cell = ws[filename_cell_addr]
        part = get_filename_cell_value(filename_cell)
        if part and isinstance(filename_cell.value, (datetime.date, datetime.datetime)):
            curr_import_message = add_to_message(
                curr_import_message, f"filename in cell '{filename_cell_addr}', sheet '{ws.title}' "
                                     f"is stored as a date; read as '{part}'")
        if part:
            filename_parts.append(part)
    filename = ",".join(filename_parts) or None
    curated_filename = filename
    filename_from_label = label.lstrip("/").replace("/", "-")
    if filename:
        if not verify_filename_in_label(filename, label):
            mess = f"Filename {filename} does not match the label {label}, row {r}, sheet '{ws.title}'"
            _logger.warning(mess)
            curr_import_message = add_to_message(curr_import_message, mess)
    else:
        filename = filename_from_label

    root_label = get_root_label(label)
    process_code = get_cell_value(ws[f"{chr(ord(case_num_col) + process_code_col_offs)}{r}"], True)  # F
    process_code, curr_import_message = normalize_process_code(process_code, curr_import_message)

    when_transcribed = when_transcribed_as_text(ws[when_transcribed_cell_addr])

    doc_type = get_cell_value(ws[f"{chr(ord(case_num_col) + doc_type_col_offs)}{r}"], True)  # D
    doc_type = normalize_doc_type(doc_type)
    description_cell_addr = f"{chr(ord(case_num_col) + description_col_offs)}{r}"
    curr_import_message, doc_links = get_doc_links(
        ws, description_cell_addr, curr_import_message, raw_url, note_self_link=wiki_spreadsheet)
    content_code = get_cell_value(ws[f"{chr(ord(case_num_col) + content_code_col_offs)}{r}"], True)  # E
    comments = get_cell_value(ws[comments_cell_addr])
    processor = combine_cell_value(ws[processor_cell_addr1], ws[processor_cell_addr2])
    pages_processed = get_cell_int_value(ws[pages_processed_cell_addr1]) + \
        get_cell_int_value(ws[pages_processed_cell_addr2])

    anomaly, anomaly_comment = check_colour(ws, r, case_num_col, comments_col + 8)

    if not doc_links and any((doc_type, content_code, process_code, comments, curated_filename,
                              processor, pages_processed, when_transcribed, language)):
        # no file yet, but the row holds the team's work (columns D..O): keep it
        # on a self-link record, which the updater copies onto the page's file
        # once the wiki links one (see DatabaseUpdater._propagate_kept_doc_curation)
        doc_links = [canonical_wiki_url(raw_url)]
        curr_import_message = add_to_message(
            curr_import_message, f"{NO_FILE_LINK_MSG} in cell '{description_cell_addr}', sheet '{ws.title}'")

    add_page({
        "title": title,
        "url": raw_url,
        "label": label,
        "root_label": root_label,
        "seq_label": sequential_page_label(label),
        "level": level,
        "change_date": change_date,
        "reference_date": timestamp,
        "description": get_cell_value(ws[f"{chr(ord(case_num_col) + description_col_offs)}{r}"]),
        "years": get_cell_value(ws[f"{chr(ord(case_num_col) + years_col_offs)}{r}"]),
        "source_type": curr_source_type,
        "parent": opus_title,
        "parent_url": opus_url,
        "doc_links": doc_links,  # B
        "OLD_doc_type": doc_type,  
        "OLD_content_code": content_code,  # E
        "OLD_process_code": process_code,
        "import_message": curr_import_message,
        # the columns for the following cells are not fixed
        "comments": comments,
        "filename": filename,
        "processor": processor,
        "pages_processed": pages_processed,
        "when_transcribed": when_transcribed,
        "language": language,
        "anomaly" : anomaly,
        "anomaly_comment": anomaly_comment,
    }, page_table)


def normalize_process_code(process_code: str | None, import_message: str) -> tuple[str | None, str]:
    if process_code:
        # Remove trailing tab ('\\t') and spaces from the given string if present.
        process_code = process_code.removesuffix('\t').rstrip(" ")

        valid_options = ["C1", "C2", "C3", "DP", "FX", "NO", "P1", "P2"]
        error_code = "E"
        if process_code not in valid_options:
            message = f"{process_code} is not a valid process code, changed to {error_code}"
            _logger.warning(message)
            import_message = add_to_message(import_message, message)
            process_code = error_code

    return process_code, import_message


# Legacy spreadsheet codes -> the new Documents fields (Nov 2026 schema). Codes
# not listed here (doc types C and L, process code E, or anything
# unrecognized) have no direct equivalent and leave the new field blank.
OLD_DOC_TYPE_MAP = {
    "V": "Vitals",
    "M": "Vitals",  # obsolete code for V, see normalize_doc_type
    "P": "Residence & Identity",
    "O": "Other",
}

OLD_PROCESS_CODE_MAP = {
    "C1": "check",
    "C2": "postpone",
    "P1": "save",
    "P2": "save",
    "C3": "save",   # also flagged as an anomaly, see OLD_PROCESS_CODE_ANOMALIES
    "DP": "duplicate",
    "NO": "reject",
    "FX": "defer",
}

# old process codes that also set the anomaly flag, with its anomaly_comment
_EXTERNALLY_INDEXED = "externally_indexed"
OLD_PROCESS_CODE_ANOMALIES = {
    "C3": "formerly C3 process code",
}

_OLD_CODE_SPLIT_RE = re.compile(r"[,/\s]+")

def map_old_doc_type(old_doc_type) -> list[str]:
    """Map an OLD_doc_type value (one code, a "/" or "," separated string, or a
    list of codes) to a list of new doc_type values; empty if none map."""
    if not old_doc_type:
        return []
    codes = old_doc_type if isinstance(old_doc_type, (list, tuple)) else \
        _OLD_CODE_SPLIT_RE.split(str(old_doc_type))
    result = []
    for code in codes:
        new_value = OLD_DOC_TYPE_MAP.get(str(code).strip().upper())
        if new_value and new_value not in result:
            result.append(new_value)
    return result

def map_old_process_code(old_process_code) -> str | None:
    """Map an OLD_process_code value to the new process_code, or None if it
    has no equivalent."""
    if not old_process_code:
        return None
    return OLD_PROCESS_CODE_MAP.get(str(old_process_code).strip().upper())

def new_codes_from_old(doc_payload: dict) -> dict:
    """New doc_type / process_code values derived from the OLD_* fields of a
    Documents payload. Each new field is included whenever its old field is in
    the payload, as None when the old code has no equivalent, so a re-import
    clears a value set since the last import (the spreadsheet is the source).
    An old process code listed in OLD_PROCESS_CODE_ANOMALIES also sets anomaly
    and anomaly_comment; other codes leave those fields alone. index_process_type
    goes with process_code: "externally_indexed" for a "save" document with a
    when_transcribed value, otherwise blank."""
    result = {}
    if "OLD_doc_type" in doc_payload:
        result["doc_type"] = map_old_doc_type(doc_payload["OLD_doc_type"]) or None
    if "OLD_process_code" in doc_payload:
        old_code = doc_payload["OLD_process_code"]
        result["process_code"] = map_old_process_code(old_code)
        transcribed = str(doc_payload.get("when_transcribed") or "").strip()
        result["index_process_type"] = (_EXTERNALLY_INDEXED
                                        if result["process_code"] == "save" and transcribed else None)
        anomaly = OLD_PROCESS_CODE_ANOMALIES.get(str(old_code or "").strip().upper())
        if anomaly:
            result["anomaly"] = True
            result["anomaly_comment"] = anomaly
    return result

def slice_at_second_hyphen(text: str) -> str:
    parts = text.split("-")
    if len(parts) >= 3:
        return "-".join(parts[:2])
    return text

def process_worksheets(worksheets, wiki_spreadsheet: bool, archive_name: str,
                       archive_cyrillic_name: str, page_table=None):
    if not page_table:
        page_table = []
    hdr_row = 1
    archive_url = ''  #we assume the archive sheet is the first in the spreadshee
    fund_url = ''  #we assume the opus sheets come after the corresponding fund sheet -
    # this is wrong for DAHEO-D-archive-20260321.xlsx
    prev_fund_name = '-1'
    fund_dictionary = {}

    for sheet in worksheets:
        try:
            if archive_name == "DAHMO-R" and 'individuals' in sheet.title:
                # Juliana's instruction
                _logger.info(f"skipping worksheet {sheet.title}")
                continue

            _logger.info(f"processing worksheet: {sheet.title}")
            change_date_col = find_header_in_row(sheet, hdr_row, "I", "Z", CHANGE_DATE_HDR)
            if change_date_col is None:
                raise ValueError("No 'change date:' column, cannot proceed")
            ref_date_col = find_header_in_row(sheet, hdr_row, chr(change_date_col + 2), "Z", REF_DATE_HDR)
            if ref_date_col is None:
                if archive_name == "DAHO" or archive_name == "DAOO":
                    # Juliana's recommendation for these specific spreadsheets
                    ref_date_col = change_date_col + 3
                    cell_addr = f"{chr(ref_date_col + 1)}1"
                    date = get_cell_value(sheet[cell_addr])
                    _logger.warning(f"No 'change date:' column, proceeding anyway with date {date}")
                else:
                    raise ValueError("No 'reference date:' column in worksheet: {sheet.title}")

            num_attributes, fund_opus_attributes = count_fund_opus_attributes(sheet, change_date_col)
            archive_unit_name = archive_name  #unit is either archive, or fund, or opus
            archive_unit_cyrillic_name = archive_cyrillic_name
            for attribute in fund_opus_attributes:
                archive_unit_name = f"{archive_unit_name}/{attribute}"
                archive_unit_cyrillic_name = f"{archive_unit_cyrillic_name}/{attribute}"

            # for DAHMO-K-wiki-20250820.xlsx, there are no attributes on the opus page
            import_message = ""
            header = get_cell_value(sheet['B6'])
            if 'Case description, file link' == header and num_attributes == 0:
                num_attributes = 2
                fund_opus_attributes = ['', '']

            match num_attributes:
                case 2:
                    fund_name = fund_opus_attributes[0]
                    opus_name = fund_opus_attributes[-1]
                    if not fund_name:
                        is_opus_format, fund_name, opus_name = verify_opus_format(sheet.title)
                        if not is_opus_format and opus_name:
                            raise ValueError(f"Opus sheet name {sheet.title} is not of standard format")

                    if fund_name != prev_fund_name:
                        correct_format, fund_idx = verify_fond_format(fund_name)
                        if not correct_format and fund_name:
                            raise ValueError(f"Fund name {fund_name} is not of standard format")

                        fund_url = fund_dictionary.get(fund_idx)

                    if not fund_url:
                        import_message = f"No URL for fund {fund_name}, sheet {sheet.title}"
                        if archive_url:
                            fund_url = archive_url
                            import_message = (f"{import_message} - using the archive URL {archive_url} "
                                              f"instead for the parent")
                        _logger.warning(import_message)

                    page_table = process_opus_sheet(sheet, wiki_spreadsheet, archive_unit_name,
                                                    archive_unit_cyrillic_name, fund_name, opus_name, fund_url,
                                                    change_date_col, ref_date_col, import_message, page_table)
                case 1:
                    fund_name = fund_opus_attributes[0]
                    prev_fund_name = fund_name
                    page_table, fund_url = process_fund_sheet(sheet, wiki_spreadsheet, archive_url, archive_name,
                                                              fund_name, archive_unit_cyrillic_name, change_date_col,
                                                              ref_date_col, page_table)
                case 0:
                    page_table, archive_cyrillic_name, archive_url, fund_dictionary = (
                        process_archive_sheet(sheet, wiki_spreadsheet, archive_unit_name,
                        archive_unit_cyrillic_name, change_date_col, ref_date_col, page_table))
                case _:
                    raise ValueError(f"{num_attributes} for worksheet {sheet.title}")

        except Exception as e:
            e.args = (f"{e} | error in sheet {sheet.title}", *e.args[1:])
            raise  # re-raise same exception with modified message
    return page_table


def import_spreadsheet(sw_filepath, actually_write=True):
    db = Database()
    workbook = load_workbook(sw_filepath, data_only=True)
    archive_name = ""  # default
    archive_cyrillic_name = ""  # default
    substring = ""  # default
    if "-wiki" in sw_filepath.lower():
        wiki_spreadsheet = True
        substring = "-wiki"
    else:
        wiki_spreadsheet = False
        if "-archive" in sw_filepath.lower():
            substring = "-archive"

    if substring:
        file_name = os.path.basename(sw_filepath)
        archive_substring_position = file_name.find(substring)
        if archive_substring_position != -1:
            archive_name = file_name[0: archive_substring_position]
        else:
            _logger.error(f"Spreadsheet file name {file_name} contains neither 'wiki' nor 'archive'")
            return

        #the file name may contain suffixes like "-general" or "-fund280"
        archive_name = slice_at_second_hyphen(archive_name)

        if wiki_spreadsheet:
            archive_cyrillic_name = archive_name  # default for wiki
        else:
            archive_cyrillic_name = archive_name_to_cyrillic(archive_name)

    with _ExcelDisplayTextWorkbook(sw_filepath, workbook):
        page_data = process_worksheets(workbook, wiki_spreadsheet, archive_name, archive_cyrillic_name)

    if not actually_write:
        return

    # Step 1: validate all page records, remove any invalid ones
    output_pages_dict = {}
    page_data_dict = {}
    _logger.info(f"Upserting: {len(page_data)} pages")

    for page in page_data:
        title = page.get("title")
        if not title:
            _logger.warning(f"Cannot import page with no title: parent={page.get('parent')}, label={page.get('label')}")
            continue

        # upload the page record
        page_payload = {k: v for k, v in page.items() if k not in DOC_ONLY_FIELDS}
        abort_page = False
        while True:
            try:
                # attempt to encode page payload to verify correctness
                db.encode_records("Pages", [page_payload])
                break
            except InvalidFieldValue as err:
                _logger.error(f"malformed value: {err}, title: {page_payload["title"]}")
                abort_page = True
                break

        if abort_page:
            _logger.error(f"skipping malformed page record: {title}")
            continue
        url = page.get("url")
        page_data_dict[url] = page

        # check whether we have already a page with the same URL
        if url in output_pages_dict:
            existing_payload = output_pages_dict[url]
            # unite the document lists
            doc_links1 = existing_payload.get("doc_links")
            if doc_links1:
                docs_data1 = existing_payload.get("docs_data")
                doc_links2 = page_payload.get("doc_links")
                if doc_links2:
                    doc_links = doc_links1 + doc_links2
                    docs_data = docs_data1 + page_payload.get("docs_data")
                else:
                    doc_links = doc_links1
                    docs_data = docs_data1
                # delete duplicate links
                doc_links = list(set(doc_links))
                docs_data = list({doc.get_field("doc_url"): doc for doc in docs_data}.values())
                if doc_links and doc_links1 != doc_links2:
                    mess = (f"Uniting document lists for pages {page.get('title')} and "
                        f"{existing_payload.get("title")}")
                    _logger.warning(mess)
                    import_message = page_payload.get("import_message")
                    import_message = add_to_message(import_message, mess)
                    page_payload["import_message"] = import_message
                    page_payload["doc_links"] = doc_links
                    page_payload["docs_data"] = docs_data
            # fix the title and the label
            title1 = existing_payload.get("title", "")
            title2 = page_payload.get("title", "")
            if title1 != title2:
                cyr_name_in_tile1 = archive_cyrillic_name in title1 
                cyr_name_in_tile2 = archive_cyrillic_name in title2
                title1_has_digit = any(char.isdigit() for char in title1)
                title2_has_digit = any(char.isdigit() for char in title2)
                if cyr_name_in_tile1 and not cyr_name_in_tile2:
                    new_title = title1
                elif not cyr_name_in_tile1 and cyr_name_in_tile2:
                    new_title = title2
                elif cyr_name_in_tile1 and cyr_name_in_tile2:
                    if title1_has_digit and not title2_has_digit:
                        new_title = title1
                    elif not title1_has_digit and title2_has_digit:
                        new_title = title2
                    else:
                        new_title = url_to_title(url)
                else:
                    new_title = url_to_title(url)
                _logger.warning(f"Instead of titles {title1} and {title2}, using {new_title}")
                page_payload["title"] = new_title
            label1 = existing_payload.get("label")
            label2 = page_payload.get("label")
            if label1 != label2:
                new_label = page_label(page_payload["title"])
                _logger.warning(f"Instead of labels {label1} and {label2}, using {new_label}")
                page_payload["label"] = new_label


        output_pages_dict[url] = page_payload

    output_pages = list(output_pages_dict.values())

    # Step 2: batch write the page records and preserve id
    _logger.info(f"Writing {len(output_pages)} page records to db")
    output_ids = db.write("Pages", output_pages)
    for output_page, record_id in zip(output_pages, output_ids):
        output_page["Id"] = record_id

    # Step 3: form dict by page title
    page_dict: dict[str, dict[str, Any]] = {page["url"]: page for page in output_pages}

    # Step 4: locate all parents and link to children
    parent_dict: dict[str, dict[str, Any]] = {}
    for page in page_dict.values():
        parent_url = page.get("parent_url")
        if isinstance(parent_url, str):
            parent_page = parent_dict.get(parent_url)
            if not parent_page:
                parent_page = page_dict.get(parent_url)
            if parent_page:
                parent_dict[parent_url] = parent_page
                child_ids = parent_page.get("child_ids", [])
                child_ids.append(page["Id"])
                parent_page["child_ids"] = child_ids

    # Step 5: link parents to their children
    # Build ID -> URL mapping for cycle detection
    id_to_url = {page["Id"]: page["url"] for page in output_pages}

    for parent in parent_dict.values():
        child_ids = parent.get("child_ids")
        if isinstance(child_ids, list) and child_ids:
            parent_url = parent["url"]
            # Filter out child IDs that would create cycles
            safe_child_ids = []
            for child_id in child_ids:
                child_url = id_to_url.get(child_id)
                if child_url and not would_create_cycle(parent_url, child_url, page_dict):
                    safe_child_ids.append(child_id)
                elif child_url:
                    _logger.warning(f"Skipping link that would create cycle: {parent_url} -> {child_url}")

            if safe_child_ids:
                _logger.info(f"Linking {len(safe_child_ids)} children for {parent['title']}")
                try:
                    retry_on_transient_error(
                        db.create_links,
                        "Pages",
                        "children",
                        parent["Id"],
                        safe_child_ids)
                except FailedIO as e:
                    _logger.error(f"Failed to link children for {parent['title']} ({parent['Id']}): {e}")
            else:
                _logger.warning(f"No safe children to link for {parent['title']} (all would create cycles)")

    # Step 6: create records for all linked docs
    output_docs: dict[str, dict[str, Any]] = {}
    doc_link_dict: dict[str, list[dict[str, Any]]] = {}
    for output_page in output_pages:
        page_url = output_page.get("url")
        output_data_set = page_data_dict.get(page_url, {})
        doc_links = output_data_set.get("doc_links")
        if doc_links and isinstance(doc_links, str):
            doc_links = [doc_links]
        docs_data = output_data_set.get("docs_data")
        assert len(doc_links) == len(docs_data),  (f"There are {len(doc_links)} document links but "
             f"{len(docs_data)} document data sets for {output_data_set.get("label")}!")
        if doc_links:
            if not isinstance(doc_links, list):
                raise TypeError("doc_links must be str or list")

            for doc_data in docs_data:
                doc_url = doc_data.get_field("doc_url")
                doc_url, doc_availability = doc_link_availability(
                    doc_url, page_url, output_data_set.get("availability"))
                # quote for document titles that contain protected characters such as "?"
                quoted_record = form_document_record(doc_url)

                # OLD_page_description keeps the spreadsheet description: page_description
                # is overwritten from the wiki by the updater's page lookups.
                doc_payload: dict[str, Any] = {
                    "page_description": output_data_set["description"],
                    "OLD_page_description": output_data_set.get("OLD_description") or output_data_set["description"],
                }

                for joint_field in DOC_AND_PAGE_FIELDS:
                    if joint_field in output_data_set:
                        doc_payload[joint_field] = output_data_set[joint_field]
                if doc_availability is not None:
                    doc_payload["availability"] = doc_availability
                doc_payload.update(quoted_record)

                for k in DOC_ATTRIBUTES:
                    doc_payload[k] = doc_data.get_field(k)

                for doc_field in DOC_ONLY_FIELDS_ALL_CAPS:
                    if doc_field in doc_payload and doc_payload[doc_field] is not None:
                        # a blank cell is no code, not "" (an invalid select value)
                        doc_payload[doc_field] = doc_payload[doc_field].strip().upper() or None

                # carry the legacy codes over to the new doc_type / process_code
                doc_payload.update(new_codes_from_old(doc_payload))

                link = quoted_record["url"]
                prior_payload = output_docs.get(link)
                if prior_payload:
                    # Several links can collapse onto one document (e.g. a wikisource
                    # and a commons link to the same file -- see normalize_url). The
                    # last payload wins, as before; keep the wikisource link from
                    # whichever payload had it, and flag curated values that would
                    # be silently replaced so they can be reviewed.
                    if prior_payload.get("wikisource_url") and not doc_payload.get("wikisource_url"):
                        doc_payload["wikisource_url"] = prior_payload["wikisource_url"]
                    conflicts = sorted(
                        k for k in DOC_ATTRIBUTES
                        if prior_payload.get(k) and doc_payload.get(k)
                        and prior_payload[k] != doc_payload[k]
                    )
                    if conflicts:
                        msg = (f"rows linking {link} disagree on {conflicts}; "
                            f"keeping {[doc_payload[k] for k in conflicts]}, "
                            f"dropping {[prior_payload[k] for k in conflicts]}")
                        import_message = doc_payload.get("import_message", "")
                        if import_message:
                            import_message += "; "
                        import_message += msg
                        doc_payload["import_message"] = import_message
                        _logger.warning(f"import: {msg}")
                output_docs[link] = doc_payload
                linked_docs = doc_link_dict.get(output_page["url"], [])
                linked_docs.append(doc_payload)
                doc_link_dict[output_page["url"]] = linked_docs

    # Step 7: write doc records to db
    all_docs = list(output_docs.values())
    _logger.info(f"Writing {len(all_docs)} doc records")

    doc_ids = db.write("Documents", all_docs)
    for doc_id, doc in zip(doc_ids, all_docs):
        output_docs[doc["url"]]["Id"] = doc_id

    # Step 8: link pages to docs
    page_links = {}
    page_titles = {}
    for page_url, linked_docs in doc_link_dict.items():
        page_id = page_dict[page_url]["Id"]
        page_titles[page_id] = page_dict[page_url]["title"]
        page_links[page_id] = [output_docs[d["url"]]["Id"] for d in linked_docs]
    link_pages_to_docs(db, page_links, page_titles)

    timer.report()  # See average time spent in DB functions


_LINK_CHECK_CHUNK = 100   # page ids per "which already have doc links?" query

def link_pages_to_docs(db, page_links, page_titles=None):
    """
    Link each page to its documents: page_links is {page Id: [document Ids]}.

    Pages with no doc links yet are linked in bulk (set_links: one request
    per 100 pages instead of one per page). set_links replaces a page's whole
    link set, so a page that already has doc links (from an earlier sheet of
    the same archive, or an earlier update) is added to one at a time with
    create_links, as before, and keeps its existing links.
    """
    if not page_links:
        return
    page_titles = page_titles or {}
    ids = list(page_links)
    linked = set()
    try:
        for i in range(0, len(ids), _LINK_CHECK_CHUNK):
            chunk = ids[i:i + _LINK_CHECK_CHUNK]
            cursor = None
            while True:
                recs, cursor = retry_on_transient_error(
                    db.scan, "Pages", limit=_LINK_CHECK_CHUNK, cursor=cursor, fields=["Id"],
                    where=And(("Id", "in", chunk), ("doc_links", "notblank", None)))
                linked.update(r["Id"] for r in recs)
                if not cursor:
                    break
    except FailedIO as e:
        # can't tell which pages are empty: link them all one at a time
        _logger.error(f"Couldn't check existing doc links ({e}); linking pages one at a time")
        linked = set(ids)

    fresh = {pid: targets for pid, targets in page_links.items() if pid not in linked}
    if fresh:
        _logger.info(f"Adding doc links for {len(fresh)} pages in bulk")
        try:
            retry_on_transient_error(db.set_links, "Pages", "doc_links", fresh)
        except FailedIO as e:
            # nothing is lost by redoing them one by one: create_links only adds
            _logger.error(f"Bulk doc linking failed ({e}); linking those pages one at a time")
            linked.update(fresh)

    for page_id in (pid for pid in page_links if pid in linked):
        title = page_titles.get(page_id, page_id)
        _logger.info(f"Adding doc links for {title} ({page_id}): {page_links[page_id]}")
        try:
            retry_on_transient_error(db.create_links, "Pages", "doc_links", page_id, page_links[page_id])
        except FailedIO as e:
            _logger.error(f"Failed to link docs for {title} ({page_id}): {e}")


def process_dir(dir_path, actually_write=True):
    dir_path = Path(dir_path)
    errors_file = dir_path / 'SummaryInfo.txt'
    with errors_file.open('a', encoding='utf-8') as f:
        for entry in dir_path.glob('*.xlsx'):
            if entry.is_file():
                start = time.perf_counter()
                msg = f"{Fore.GREEN}Processing the spreadsheet {entry}{Fore.RESET}"
                _logger.info(msg)
                f.write(msg + "\n")
                try:
                    import_spreadsheet(str(entry), actually_write)
                except (ValueError, TypeError, ZeroDivisionError) as e:
                    error_msg = f"Error processing {entry}: {e}\n"
                    f.write(error_msg)
                    _logger.info(f"{Fore.RED}{error_msg}{Fore.RESET}")
                end = time.perf_counter()
                f.write(f"Elapsed: {end - start:.2f} seconds\n")
                f.flush()


#testing
if __name__ == "__main__":
#    filepath = "C:/jewishGen/Import2DB/SourceSpreadsheets/All/DAZHO-D-wiki-20261204.xlsx"
#    filepath = "C:/jewishGen/Import2DB/SourceSpreadsheets/All/DAOO-D-wiki-20261203.xlsx"
#    import_spreadsheet(filepath, True)
    _dir_path = r"C:\jewishGen\Import2DB\SourceSpreadsheets\Test"
    process_dir(_dir_path)
