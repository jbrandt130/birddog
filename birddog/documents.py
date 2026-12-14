"""
Documents curation workflow rules for the Documents tab.

Plain functions with no Flask, so the service layer (service.py) stays thin
and the rules can be tested on their own:

    - which documents a user can see, as a filter for Database.scan()/count()
    - which process-code actions apply to a document
    - which fields a request may change, and the field values to write
    - list/detail/update operations for the /documents routes; these take the
      Database as an argument (abstract_database interface only)

Privileges (birddog/user.py DOC_PRIVILEGES) only decide what a user can SEE:
the process codes on offer and whether anomaly-flagged documents show. The
actions offered depend only on the document's process code (and, for "save"
documents, its save_status), never on the privilege (agreed design,
2026-11-19). Only doc_admin sees "save" documents, so Schedule/Unschedule
are doc_admin's alone; plan_update() checks that explicitly as well. The
server still checks that each document a request touches is one the user
can see.

Comments: an action's comment always appends, on a new line after the
document's current comments. The client prefills a stamp (see
comment_stamp()) that the user may edit before submitting. The comments
field itself is also curated directly (user, 2026-12-10, issue #180), so a
curator can correct or clear it; a request may carry both, in which case the
appended text goes after the edited body. The client shows the old and new
text side by side before saving, since an edit can drop someone else's note.
"""

import hashlib
from urllib.parse import unquote

from birddog.abstract_database import And, Or

# ---------------------------------------------------------------------------
# Process codes and privileges
# ---------------------------------------------------------------------------

BLANK = ""   # stands for a blank process_code in filters and actions

PROCESS_CODES = ("new", "duplicate", "check", "postpone", "review", "escalate", "reject", "defer", "save")
END_CODES = ("reject", "defer", "save")

# process-code actions offered from each code (user, 2026-11-28). Flag/clear
# anomaly is offered for every code on top of these. "check" from reject,
# defer or postpone is shown as "Back to check". Only doc_admin sees
# postponed documents, so postponing takes a document out of other users' lists.
#
# new and blank reach review and escalate directly (user, 2026-12-11): the
# first pass is triage, so whoever works the new queue sends each document to
# the stage it actually needs, rather than pushing everything through check
# and making the checker move it on again. Only doc_admin sees new or blank,
# so this widens nobody else's options.
CODE_ACTIONS = {
    BLANK:      ("check", "review", "escalate", "reject", "defer", "postpone", "save"),
    "new":      ("check", "review", "escalate", "reject", "defer", "postpone", "save"),
    "check":    ("review", "reject", "defer", "postpone", "save"),
    "review":   ("escalate", "reject", "defer", "postpone", "save"),
    "escalate": ("reject", "defer", "postpone", "save"),
    "reject":   ("check", "save"),
    "postpone": ("check", "reject", "save"),
    "defer":    ("check", "reject", "save"),
    "save":     (),
}

# process codes each privilege can see; duplicate is never listed (it is
# effectively rejected: the prevailing doc goes through the workflow)
VISIBLE_CODES = {
    "doc_check": ("check",),
    "doc_review": ("check", "review"),
    "doc_escalate": ("check", "review", "escalate"),
    "doc_admin": ("new", "check", "postpone", "review", "escalate", "reject", "defer", "save", BLANK),
}
# documents ready for curation; applied to every list, on top of the
# privilege filter. Opening or changing a document does not re-check these:
# background updates may flip them (e.g. lookup_status) while someone is
# working on it. Duplicates need no filter of their own (and is_duplicate is
# a rollup, kept out of queries): birddog-created ones have process code
# "duplicate", which no privilege lists; imported ones are anomaly-flagged.
IMPLICIT_FILTERS = (
    ("availability", "eq", "linked"),
    ("lookup_status", "eq", "valid"),
    ("dupes_checked", "eq", True),
)

# a "save" document's actions depend on its save_status (user, 2026-11-28):
# schedule/unschedule move it between pending and scheduled (the uploader
# takes scheduled ones and sets complete, error or collision); error and
# collision can be retried (after a filename change for a collision) or
# rejected. Complete offers nothing.
#
# Blank offers what pending does (user, 2026-12-10): it is an import's
# unverified claim that the document was saved, and pending is that same claim
# queued to be made true, so the moves are the same. Scheduling it is the way
# to verify it - the uploader either puts the file on the repo and sets
# complete itself, or reports a collision for someone to look at. There is
# deliberately no action that writes "complete": only birddog finding the
# document's bytes on the repo (see ftp.py link_policy_fields) or the uploader
# putting them there may do that, never a person asserting it.
#
# Leaving save clears save_status and index_process_type.
SAVE_STATUSES = ("pending", "scheduled", "error", "collision", "complete")
SAVE_STATUS_ACTIONS = {
    BLANK:       ("schedule", "check", "reject", "defer", "postpone"),
    "pending":   ("schedule", "check", "reject", "defer", "postpone"),
    "scheduled": ("unschedule",),
    "error":     ("schedule", "reject"),
    "collision": ("schedule", "reject"),
}
SCHEDULE_ACTIONS = ("schedule", "unschedule")
SCHEDULE_PRIVILEGES = ("doc_admin",)

# how a saved document is to be indexed: the Save dialog's choice, written to
# index_process_type; save_status "pending" marks the file for the upload.
# The dialog may also leave it blank (None, shown as "(blank)").
INDEX_PROCESS_TYPES = ("externally_indexed", "internally_indexed", "not_indexed")
DEFAULT_INDEX_PROCESS_TYPE = "externally_indexed"

# privileges that see anomaly-flagged documents
ANOMALY_PRIVILEGES = ("doc_escalate", "doc_admin")

ANOMALY_ACTIONS = ("anomaly", "clear_anomaly")
ACTIONS = ("check", "review", "escalate", "postpone") + END_CODES + SCHEDULE_ACTIONS + ANOMALY_ACTIONS

# fields a user edits directly (process_code and anomaly change only through
# actions)
CURATED_FIELDS = ("filename", "language", "doc_type", "doc_structure", "doc_scope",
                  "index_process_type", "comments")
# curated only while a "save" document waits to be scheduled (user, 2026-11-28)
PENDING_SAVE_FIELDS = ("index_process_type",)
MULTI_FIELDS = ("language", "doc_type", "doc_structure", "doc_scope")

# grid columns that can be sorted, and the stored field each sorts on
SORT_FIELDS = {
    "label": "seq_label",
    "process_code": "process_code",
    "native_description": "native_description",
    "description": "description",
    "page_native_description": "page_native_description",
    "page_description": "page_description",
    "years": "years",
    "page_count": "page_count",
    "byte_size": "byte_size",
    "doc_type": "doc_type",
    "doc_structure": "doc_structure",
    "doc_scope": "doc_scope",
    "language": "language",
    "filename": "filename",
    "save_status": "save_status",
    "index_process_type": "index_process_type",
    "anomaly_comment": "anomaly_comment",
    "comments": "comments",
    "last_updated": "UpdatedAt",
}

class DocumentError(ValueError):
    """A Documents request is invalid (maps to HTTP 400)."""

class DocumentAccessError(DocumentError):
    """The user may not see or change this document (maps to HTTP 403)."""

class DocumentNotFound(DocumentError):
    """No document with that Id (maps to HTTP 404)."""

def _doc_privileges(privileges):
    return [p for p in VISIBLE_CODES if p in set(privileges or ())]

def can_curate(privileges):
    """True if the user has any document privilege (empty = deactivated)."""
    return bool(_doc_privileges(privileges))

def visible_codes(privileges):
    """Process codes the user can see, in workflow order (BLANK last)."""
    seen = set()
    for p in _doc_privileges(privileges):
        seen.update(VISIBLE_CODES[p])
    order = list(PROCESS_CODES) + [BLANK]
    return [c for c in order if c in seen]

def sees_anomalies(privileges):
    return any(p in ANOMALY_PRIVILEGES for p in _doc_privileges(privileges))

def reachable_actions(privileges):
    """
    Actions the user could ever be offered, given the codes they can see.

    The toolbar shows a button for each of these, greyed when it does not
    apply to the document in hand, and leaves out the rest: a checker never
    has a "review" document selected, so Escalate would be greyed forever and
    only adds noise. Derived from CODE_ACTIONS so the rules stay in one place.
    """
    acts = set()
    for code in visible_codes(privileges):
        acts.update(CODE_ACTIONS.get(code, ()))
        if code == "save":
            # a save document's moves come from its save_status instead
            for status_actions in SAVE_STATUS_ACTIONS.values():
                acts.update(status_actions)
    return [a for a in ACTIONS if a in acts]

# ---------------------------------------------------------------------------
# Listing: filters and sort
# ---------------------------------------------------------------------------

def _code_condition(code):
    if code == BLANK:
        return ("process_code", "blank", None)
    return ("process_code", "eq", code)

def label_prefix_filter(prefix):
    """
    Whole path fragments, as wiki._title_prefix_match: "DAHMO/5/1" matches
    DAHMO/5/1 and DAHMO/5/1/4 but not DAHMO/5/10.
    """
    prefix = (prefix or "").strip().strip("/")
    if not prefix:
        return None
    return Or(("label", "eq", prefix), ("label", "startswith", prefix + "/"))

def list_filter(privileges, process_code=None, label_prefix=None, anomalies_only=False,
                save_status=None, doc_type=None):
    """
    Filter for listing documents: the user's visibility rules combined with
    the filters they chose. process_code=None means every visible code;
    save_status (one of SAVE_STATUSES or BLANK) narrows a "save" list;
    doc_type (one option, e.g. "Vitals"; None = any) keeps documents whose
    doc_type includes it.

    Raises DocumentAccessError if the user has no document privilege or asks
    for a process code or anomalies they cannot see, and DocumentError for a
    save_status without process code "save".
    """
    if not can_curate(privileges):
        raise DocumentAccessError("no document privileges")
    codes = visible_codes(privileges)
    if process_code is not None:
        if process_code not in codes:
            raise DocumentAccessError(f"process code not available: {process_code!r}")
        codes = [process_code]
    conditions = [Or(*[_code_condition(c) for c in codes]), *IMPLICIT_FILTERS]
    if save_status is not None:
        if process_code != "save":
            raise DocumentError("save_status filters only the save process code")
        if save_status == BLANK:
            conditions.append(("save_status", "blank", None))
        elif save_status in SAVE_STATUSES:
            conditions.append(("save_status", "eq", save_status))
        else:
            raise DocumentError(f"unknown save_status: {save_status!r}")
    if anomalies_only:
        if not sees_anomalies(privileges):
            raise DocumentAccessError("anomalies are not available")
        conditions.append(("anomaly", "eq", True))
    elif not sees_anomalies(privileges):
        conditions.append(("anomaly", "eq", False))
    if doc_type is not None:
        if not isinstance(doc_type, str) or not doc_type.strip():
            raise DocumentError(f"unknown doc_type: {doc_type!r}")
        conditions.append(("doc_type", "has", doc_type))
    prefix = label_prefix_filter(label_prefix)
    if prefix:
        conditions.append(prefix)
    return And(*conditions)

def sort_spec(column="label", ascending=True):
    """Sort keys for a grid column, with Id last so paging is stable."""
    try:
        field = SORT_FIELDS[column]
    except KeyError:
        raise DocumentError(f"cannot sort on {column!r}")
    return [(field, bool(ascending)), ("Id", True)]

# ---------------------------------------------------------------------------
# Changing a document
# ---------------------------------------------------------------------------

def _code_of(doc):
    return doc.get("process_code") or BLANK

def can_see(doc, privileges):
    """The same rule as list_filter(), applied to one record."""
    if _code_of(doc) not in visible_codes(privileges):
        return False
    return sees_anomalies(privileges) or not doc.get("anomaly")

def allowed_actions(doc):
    """Actions offered for a document; they depend only on its process code
    and, for "save" documents, its save_status."""
    if _code_of(doc) == "save":
        actions = list(SAVE_STATUS_ACTIONS.get(doc.get("save_status") or BLANK, ()))
    else:
        actions = list(CODE_ACTIONS.get(_code_of(doc), ()))
    actions.append("clear_anomaly" if doc.get("anomaly") else "anomaly")
    return actions

def append_comment(current, text):
    """Comments only ever grow: text goes on a new line after the current ones."""
    text = (text or "").strip()
    current = current or ""
    if not text:
        return current
    return f"{current}\n{text}" if current else text

def comment_stamp(name, date, from_code=None, to_code=None):
    """
    Default text the client prefills for a comment, e.g.
    "[2026-11-21 Jon Brandt] check -> review: ". date is a date/datetime or
    an ISO string. The user can edit it before submitting.
    """
    day = date.isoformat()[:10] if hasattr(date, "isoformat") else str(date)[:10]
    who = (name or "").strip()
    head = f"[{day} {who}]" if who else f"[{day}]"
    if to_code is not None:
        head += f" {from_code or '(blank)'} -> {to_code}"
    return head + ": "

def _check_curated(curated):
    if curated is None:
        return {}
    if not isinstance(curated, dict):
        raise DocumentError("curated changes must be an object")
    fields = {}
    for field, value in curated.items():
        if field not in CURATED_FIELDS:
            raise DocumentError(f"field cannot be edited: {field!r}")
        if field in MULTI_FIELDS:
            if value is None:
                value = []
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise DocumentError(f"{field} must be a list of strings")
        elif value is not None and not isinstance(value, str):
            raise DocumentError(f"{field} must be text")
        fields[field] = value
    return fields

def plan_update(doc, privileges, action=None, curated=None, comment=None,
                anomaly_comment=None, index_process_type=DEFAULT_INDEX_PROCESS_TYPE):
    """
    Work out the fields to write for one document. Values for the select
    fields are checked against the Schema by the database on write.

    Args:
        doc:             the current record (needs process_code, anomaly, comments)
        privileges:      the user's privileges
        action:          None or one of ACTIONS
        curated:         {field: value} for CURATED_FIELDS
        comment:         text appended to comments (any request may carry one)
        anomaly_comment: required for the "anomaly" action; replaces the
                         anomaly comment
        index_process_type: for "save": one of INDEX_PROCESS_TYPES, or None
                         (or "") to leave it blank

    Returns {field: value} (empty if nothing changes). The caller adds the key.

    Raises DocumentAccessError if the user cannot see the document, and
    DocumentError for an action that does not apply or bad field values.
    """
    if not can_see(doc, privileges):
        raise DocumentAccessError("document not available")
    fields = _check_curated(curated)
    for field in PENDING_SAVE_FIELDS:
        if field not in fields:
            continue
        if _code_of(doc) != "save" or doc.get("save_status") != "pending":
            raise DocumentError(f"{field} can only be changed while a save is pending")
        if fields[field] in (None, ""):
            fields[field] = None            # "(blank)"
        elif fields[field] not in INDEX_PROCESS_TYPES:
            raise DocumentError(f"unknown {field}: {fields[field]!r}")

    if action is not None:
        if action not in ACTIONS:
            raise DocumentError(f"unknown action: {action!r}")
        if action not in allowed_actions(doc):
            raise DocumentError(f"action {action!r} does not apply to process code "
                                f"{_code_of(doc) or '(blank)'}")
        if action in SCHEDULE_ACTIONS and not any(p in SCHEDULE_PRIVILEGES for p in privileges):
            raise DocumentAccessError(f"{action} is for doc_admin only")
        if action == "anomaly":
            text = (anomaly_comment or "").strip()
            if not text:
                raise DocumentError("flagging an anomaly needs an anomaly comment")
            fields.update(anomaly=True, anomaly_comment=text)
        elif action == "clear_anomaly":
            fields.update(anomaly=False, anomaly_comment="")
        elif action == "schedule":
            fields["save_status"] = "scheduled"
        elif action == "unschedule":
            fields["save_status"] = "pending"
        else:
            fields["process_code"] = action
            if _code_of(doc) == "save":
                # nothing was saved: the save settings go with the process code
                fields.update(save_status=None, index_process_type=None)
            if action == "save":
                if index_process_type == "":
                    index_process_type = None
                if index_process_type is not None and index_process_type not in INDEX_PROCESS_TYPES:
                    raise DocumentError(f"unknown index_process_type: {index_process_type!r}")
                fields.update(save_status="pending", index_process_type=index_process_type)

    if comment is not None and not isinstance(comment, str):
        raise DocumentError("comment must be text")
    if comment and comment.strip():
        # a curated edit to comments in the same request is the base to append
        # to, so the stamp lands after the edited text rather than dropping it
        base = fields["comments"] if "comments" in fields else doc.get("comments")
        fields["comments"] = append_comment(base, comment)
    return fields

# ---------------------------------------------------------------------------
# Operations for the /documents routes (Database passed in)
# ---------------------------------------------------------------------------

DOCUMENTS = "Documents"
MAX_PAGE = 100       # NocoDB caps a page at about 100 rows anyway
MAX_BATCH = 500      # documents changed by one POST

# fields the grid and info panel need for each listed document
LIST_FIELDS = (
    "label", "url", "wikisource_url", "title", "process_code", "anomaly",
    "anomaly_comment", "comments", "native_description", "description",
    "page_native_description", "page_description",
    "years", "page_count", "byte_size", "doc_type", "doc_structure",
    "doc_scope", "language", "filename", "availability", "save_status",
    "index_process_type", "level", "location_status", "num_locations",
    "CreatedAt", "UpdatedAt",
)
LOCATION_FIELDS = ("location_id", "modern_location_name", "region", "c2000_country",
                   "latitude", "longitude")
PAGE_FIELDS = ("title", "label", "url")

_COMMONS_FILE_PREFIX = "https://commons.wikimedia.org/wiki/File:"

def commons_file(url):
    """
    (file name, hash path) for a Commons File: url, else (None, None). Page
    images are at upload.wikimedia.org/wikipedia/commons/thumb/<hash path>/
    <name>/page<N>-<W>px-<name>.jpg, where the hash path is md5[0]/md5[0:2]
    of the underscored file name.
    """
    if not url or not url.startswith(_COMMONS_FILE_PREFIX):
        return None, None
    name = unquote(url[len(_COMMONS_FILE_PREFIX):]).split("?")[0].replace(" ", "_")
    if not name:
        return None, None
    digest = hashlib.md5(name.encode("utf-8")).hexdigest()
    return name, f"{digest[0]}/{digest[:2]}"

def _present(doc):
    """A record as the client sees it: list fields, actions, last_updated."""
    out = {f: doc.get(f) for f in LIST_FIELDS if f not in ("CreatedAt", "UpdatedAt")}
    out["id"] = doc.get("Id")
    out["created_at"] = doc.get("CreatedAt")
    out["updated_at"] = doc.get("UpdatedAt")
    out["last_updated"] = doc.get("UpdatedAt") or doc.get("CreatedAt")
    out["actions"] = allowed_actions(doc)
    out["commons_file"], out["commons_hash"] = commons_file(doc.get("url"))
    for f in MULTI_FIELDS:
        out[f] = out.get(f) or []
    return out

def list_documents(db, privileges, process_code=None, label_prefix=None,
                   anomalies_only=False, sort="label", ascending=True,
                   cursor=None, limit=MAX_PAGE, with_total=None, save_status=None,
                   doc_type=None):
    """
    One page of the documents the user can see.

    Returns {"documents", "next_cursor", "total"}. total is counted only on
    the first page (cursor None) unless with_total says otherwise, since it
    costs a second request and does not change while paging.
    """
    where = list_filter(privileges, process_code, label_prefix, anomalies_only, save_status,
                        doc_type)
    limit = max(1, min(int(limit or MAX_PAGE), MAX_PAGE))
    records, next_cursor = db.scan(DOCUMENTS, limit=limit, cursor=cursor, where=where,
                                   sort=sort_spec(sort, ascending), fields=list(LIST_FIELDS))
    if with_total is None:
        with_total = cursor is None
    return {
        "documents": [_present(r) for r in records],
        "next_cursor": next_cursor,
        "total": db.count(DOCUMENTS, where=where) if with_total else None,
    }

def _read_visible(db, privileges, ids):
    """Read documents by Id; every one must exist and be visible."""
    if not can_curate(privileges):
        raise DocumentAccessError("no document privileges")
    docs = db.read(DOCUMENTS, list(ids), fields=list(LIST_FIELDS))
    for record_id, doc in zip(ids, docs):
        if not doc:
            raise DocumentNotFound(f"no document {record_id}")
        if not can_see(doc, privileges):
            raise DocumentAccessError(f"document {record_id} not available")
    return docs

def get_document(db, privileges, record_id):
    """One document plus its locations and owning pages (read-only)."""
    doc = _read_visible(db, privileges, [record_id])[0]
    location_ids = db.get_links(DOCUMENTS, "locations", record_id)
    page_ids = db.get_links(DOCUMENTS, "owning_pages", record_id)
    locations = db.read("Locations", location_ids, fields=list(LOCATION_FIELDS)) if location_ids else []
    pages = db.read("Pages", page_ids, fields=list(PAGE_FIELDS)) if page_ids else []
    result = _present(doc)
    result["locations"] = [
        {"id": loc.get("Id"), "location_id": loc.get("location_id"),
         "name": loc.get("modern_location_name"), "region": loc.get("region"),
         "country": loc.get("c2000_country"),
         "latitude": loc.get("latitude"), "longitude": loc.get("longitude")}
        for loc in locations if loc]
    result["owning_pages"] = [{f: p.get(f) for f in PAGE_FIELDS} for p in pages if p]
    return result

def update_documents(db, privileges, ids, action=None, curated=None, comment=None,
                     anomaly_comment=None, index_process_type=DEFAULT_INDEX_PROCESS_TYPE):
    """
    Apply one request (curated edits, an action and/or a comment) to each of
    the documents. All-or-none for rule checks: if any document refuses, no
    document is written. Last change wins between users (no version check).

    Returns the changed documents as list_documents() presents them.
    """
    ids = _check_ids(ids)
    docs = _read_visible(db, privileges, ids)
    changes = []
    for doc in docs:
        fields = plan_update(doc, privileges, action=action, curated=curated, comment=comment,
                             anomaly_comment=anomaly_comment,
                             index_process_type=index_process_type)
        if fields:
            changes.append({"url": doc["url"], **fields})
    if not changes:
        return [_present(d) for d in docs]
    db.update(DOCUMENTS, changes)
    return [_present(d) for d in db.read(DOCUMENTS, ids, fields=list(LIST_FIELDS)) if d]

def _check_ids(ids):
    if not isinstance(ids, list) or not ids:
        raise DocumentError("ids must be a non-empty list")
    if len(ids) > MAX_BATCH:
        raise DocumentError(f"at most {MAX_BATCH} documents per request")
    if not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
        raise DocumentError("ids must be integers")
    return list(dict.fromkeys(ids))   # drop repeats, keep order
