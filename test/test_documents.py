import unittest
from datetime import date

from birddog.abstract_database import And, Or
from birddog.documents import (
    ACTIONS,
    BLANK,
    IMPLICIT_FILTERS,
    DocumentAccessError,
    DocumentError,
    allowed_actions,
    append_comment,
    can_curate,
    can_see,
    comment_stamp,
    label_prefix_filter,
    list_filter,
    plan_update,
    reachable_actions,
    sees_anomalies,
    sort_spec,
    visible_codes,
)

CHECK = ["doc_check"]
REVIEW = ["doc_review"]
ESCALATE = ["doc_escalate"]
ADMIN = ["doc_admin"]

def doc(code=None, anomaly=False, comments=None):
    return {"url": "u", "process_code": code, "anomaly": anomaly, "comments": comments}

class VisibilityTest(unittest.TestCase):

    def test_visible_codes(self):
        self.assertEqual(visible_codes(CHECK), ["check"])
        self.assertEqual(visible_codes(REVIEW), ["check", "review"])
        self.assertEqual(visible_codes(ESCALATE), ["check", "review", "escalate"])
        self.assertEqual(visible_codes(ADMIN),
                         ["new", "check", "postpone", "review", "escalate", "reject", "defer", "save", BLANK])
        self.assertNotIn("duplicate", visible_codes(ADMIN))

    def test_postpone_only_for_doc_admin(self):
        for privileges in (CHECK, REVIEW, ESCALATE):
            self.assertNotIn("postpone", visible_codes(privileges))
            self.assertFalse(can_see(doc("postpone"), privileges))
        self.assertTrue(can_see(doc("postpone"), ADMIN))
        with self.assertRaises(DocumentAccessError):
            list_filter(ESCALATE, process_code="postpone")

    def test_privileges_combine_and_ignore_others(self):
        self.assertEqual(visible_codes(["doc_check", "doc_review", "site_admin"]), ["check", "review"])
        self.assertEqual(visible_codes(["site_admin"]), [])
        self.assertFalse(can_curate(["site_admin"]))
        self.assertFalse(can_curate([]))
        self.assertFalse(can_curate(None))

    def test_reachable_actions(self):
        # the toolbar greys a stage that does not apply to the document in
        # hand, but leaves out one the privilege can never reach at all
        self.assertEqual(reachable_actions(CHECK), ["review", "postpone", "reject", "defer", "save"])
        # a checker never has a "review" document, so no Escalate button; and
        # never a new/rejected one, so no Check button
        self.assertNotIn("escalate", reachable_actions(CHECK))
        self.assertNotIn("check", reachable_actions(CHECK))
        self.assertIn("escalate", reachable_actions(REVIEW))
        # doc_admin sees every code, so every stage plus the save queue
        for action in ("check", "review", "escalate", "schedule", "unschedule"):
            self.assertIn(action, reachable_actions(ADMIN))
        # privileges combine
        self.assertEqual(reachable_actions(CHECK + ESCALATE), reachable_actions(ESCALATE))
        self.assertEqual(reachable_actions([]), [])

    def test_anomalies(self):
        self.assertFalse(sees_anomalies(CHECK + REVIEW))
        self.assertTrue(sees_anomalies(ESCALATE))
        self.assertTrue(sees_anomalies(ADMIN))

    def test_can_see(self):
        self.assertTrue(can_see(doc("check"), CHECK))
        self.assertFalse(can_see(doc("check", anomaly=True), CHECK))
        self.assertTrue(can_see(doc("check", anomaly=True), ESCALATE))
        self.assertFalse(can_see(doc("review"), CHECK))
        self.assertTrue(can_see(doc(None), ADMIN))
        self.assertTrue(can_see(doc(""), ADMIN))
        self.assertFalse(can_see(doc("duplicate"), ADMIN))

class ListFilterTest(unittest.TestCase):

    def test_checker(self):
        self.assertEqual(list_filter(CHECK),
                         And(Or(("process_code", "eq", "check")), *IMPLICIT_FILTERS, ("anomaly", "eq", False)))

    def test_admin_all_codes_no_anomaly_condition(self):
        f = list_filter(ADMIN)
        self.assertEqual(f.conditions[1:], IMPLICIT_FILTERS)
        self.assertIn(("process_code", "blank", None), f.conditions[0].conditions)

    def test_chosen_code_prefix_and_anomalies(self):
        self.assertEqual(
            list_filter(ESCALATE, process_code="review", label_prefix="DAHMO/5/1/", anomalies_only=True),
            And(Or(("process_code", "eq", "review")), *IMPLICIT_FILTERS, ("anomaly", "eq", True),
                Or(("label", "eq", "DAHMO/5/1"), ("label", "startswith", "DAHMO/5/1/"))))
        self.assertEqual(list_filter(ADMIN, process_code=BLANK),
                         And(Or(("process_code", "blank", None)), *IMPLICIT_FILTERS))

    def test_refusals(self):
        with self.assertRaises(DocumentAccessError):
            list_filter([])
        with self.assertRaises(DocumentAccessError):
            list_filter(CHECK, process_code="review")
        with self.assertRaises(DocumentAccessError):
            list_filter(ADMIN, process_code="duplicate")
        with self.assertRaises(DocumentAccessError):
            list_filter(REVIEW, anomalies_only=True)

    def test_doc_type_filter(self):
        f = list_filter(CHECK, doc_type="Vitals")
        self.assertIn(("doc_type", "has", "Vitals"), f.conditions)
        self.assertNotIn("doc_type", [c[0] for c in list_filter(CHECK).conditions if isinstance(c, tuple)])
        for bad in ("", "  ", 5):
            with self.subTest(bad=bad), self.assertRaises(DocumentError):
                list_filter(CHECK, doc_type=bad)

    def test_label_prefix(self):
        self.assertIsNone(label_prefix_filter(" / "))
        self.assertIsNone(label_prefix_filter(None))

    def test_sort(self):
        self.assertEqual(sort_spec(), [("seq_label", True), ("Id", True)])
        self.assertEqual(sort_spec("last_updated", False), [("UpdatedAt", False), ("Id", True)])
        with self.assertRaises(DocumentError):
            sort_spec("url")

class ActionsTest(unittest.TestCase):

    def test_allowed_actions(self):
        # new and blank are triage: every forward stage is reachable at once
        triage = ["check", "review", "escalate", "reject", "defer", "postpone", "save", "anomaly"]
        self.assertEqual(allowed_actions(doc(None)), triage)
        self.assertEqual(allowed_actions(doc("new")), triage)
        self.assertEqual(allowed_actions(doc("check")), ["review", "reject", "defer", "postpone", "save", "anomaly"])
        self.assertEqual(allowed_actions(doc("review")), ["escalate", "reject", "defer", "postpone", "save", "anomaly"])
        self.assertEqual(allowed_actions(doc("escalate")), ["reject", "defer", "postpone", "save", "anomaly"])
        self.assertEqual(allowed_actions(doc("reject")), ["check", "save", "anomaly"])
        self.assertEqual(allowed_actions(doc("postpone")), ["check", "reject", "save", "anomaly"])
        self.assertEqual(allowed_actions(doc("defer")), ["check", "reject", "save", "anomaly"])
        # a "save" with no save_status offers what pending does (see SaveStatusTest)
        self.assertEqual(allowed_actions(doc("save")), ["schedule", "check", "reject", "defer", "postpone", "anomaly"])
        self.assertEqual(allowed_actions(doc("duplicate")), ["anomaly"])
        self.assertEqual(allowed_actions(doc("check", anomaly=True))[-1], "clear_anomaly")

def save_doc(status, **kw):
    return {**doc("save", **kw), "save_status": status, "index_process_type": "externally_indexed"}

class SaveStatusTest(unittest.TestCase):

    def test_actions_by_save_status(self):
        self.assertEqual(allowed_actions(save_doc("pending")),
                         ["schedule", "check", "reject", "defer", "postpone", "anomaly"])
        self.assertEqual(allowed_actions(save_doc("scheduled")), ["unschedule", "anomaly"])
        self.assertEqual(allowed_actions(save_doc("error")), ["schedule", "reject", "anomaly"])
        self.assertEqual(allowed_actions(save_doc("collision")), ["schedule", "reject", "anomaly"])
        self.assertEqual(allowed_actions(save_doc("complete")), ["anomaly"])
        # blank is an import's unverified claim; it offers pending's moves, and
        # scheduling it is how it gets verified (user, 2026-12-10)
        for blank in (None, ""):
            self.assertEqual(allowed_actions(save_doc(blank)), ["schedule", "check", "reject", "defer", "postpone", "anomaly"], blank)

    def test_schedule_and_unschedule(self):
        self.assertEqual(plan_update(save_doc("pending"), ADMIN, action="schedule"), {"save_status": "scheduled"})
        self.assertEqual(plan_update(save_doc("collision"), ADMIN, action="schedule",
                                     curated={"filename": "5-1-4b"}),
                         {"filename": "5-1-4b", "save_status": "scheduled"})
        self.assertEqual(plan_update(save_doc("scheduled"), ADMIN, action="unschedule"), {"save_status": "pending"})
        self.assertEqual(plan_update(save_doc(None), ADMIN, action="schedule"), {"save_status": "scheduled"})
        with self.assertRaises(DocumentError):
            plan_update(save_doc("complete"), ADMIN, action="schedule")
        with self.assertRaises(DocumentError):
            plan_update(doc("check"), ADMIN, action="schedule")

    def test_no_action_writes_complete(self):
        # "complete" is evidence, not an assertion: only the FTP link policy
        # (ftp.py) or the uploader may write it, never a curator's action
        for status in (None, "pending", "scheduled", "error", "collision", "complete"):
            for action in ACTIONS:
                d = save_doc(status)
                if action not in allowed_actions(d):
                    continue
                planned = plan_update(d, ADMIN, action=action,
                                      anomaly_comment="x", comment=None)
                self.assertNotEqual(planned.get("save_status"), "complete",
                                    f"{status} + {action}")

    def test_schedule_is_doc_admin_only(self):
        # a document visible to others never offers schedule; check the explicit guard too
        with self.assertRaises(DocumentAccessError):
            plan_update(save_doc("pending"), ["doc_escalate"], action="schedule")

    def test_leaving_save_clears_save_settings(self):
        for status, action in (("pending", "postpone"), ("pending", "check"), ("collision", "reject"),
                              ("error", "reject"), (None, "check"), (None, "reject")):
            self.assertEqual(plan_update(save_doc(status), ADMIN, action=action),
                             {"process_code": action, "save_status": None, "index_process_type": None})
        with self.assertRaises(DocumentError):
            plan_update(save_doc("scheduled"), ADMIN, action="reject")

    def test_indexing_is_curated_while_pending(self):
        self.assertEqual(plan_update(save_doc("pending"), ADMIN, curated={"index_process_type": "not_indexed"}),
                         {"index_process_type": "not_indexed"})
        for blank in (None, ""):
            self.assertEqual(plan_update(save_doc("pending"), ADMIN, curated={"index_process_type": blank}),
                             {"index_process_type": None})
        with self.assertRaises(DocumentError):
            plan_update(save_doc("pending"), ADMIN, curated={"index_process_type": "pending"})
        for status in ("scheduled", "error", "collision", "complete", None):
            with self.assertRaises(DocumentError):
                plan_update(save_doc(status), ADMIN, curated={"index_process_type": "not_indexed"})
        with self.assertRaises(DocumentError):
            plan_update(doc("check"), CHECK, curated={"index_process_type": "not_indexed"})

    def test_save_status_filter(self):
        where = list_filter(ADMIN, process_code="save", save_status="pending")
        self.assertIn(("save_status", "eq", "pending"), where.conditions)
        where = list_filter(ADMIN, process_code="save", save_status=BLANK)
        self.assertIn(("save_status", "blank", None), where.conditions)
        with self.assertRaises(DocumentError):
            list_filter(ADMIN, process_code="check", save_status="pending")
        with self.assertRaises(DocumentError):
            list_filter(ADMIN, process_code="save", save_status="nope")

class CommentTest(unittest.TestCase):

    def test_append(self):
        self.assertEqual(append_comment(None, " a "), "a")
        self.assertEqual(append_comment("a", "b"), "a\nb")
        self.assertEqual(append_comment("a", "  "), "a")
        self.assertEqual(append_comment(None, None), "")

    def test_stamp(self):
        self.assertEqual(comment_stamp("Jon Brandt", date(2026, 11, 21), "check", "review"),
                         "[2026-11-21 Jon Brandt] check -> review: ")
        self.assertEqual(comment_stamp("", "2026-11-21T10:00:00", None, "check"),
                         "[2026-11-21] (blank) -> check: ")
        self.assertEqual(comment_stamp("Jo", date(2026, 11, 21)), "[2026-11-21 Jo]: ")

class PlanUpdateTest(unittest.TestCase):

    def test_forward_with_comment(self):
        self.assertEqual(plan_update(doc("check", comments="old"), CHECK, action="review", comment="ok"),
                         {"process_code": "review", "comments": "old\nok"})

    def test_save_sets_pending_and_index_process_type(self):
        self.assertEqual(plan_update(doc("check"), CHECK, action="save"),
                         {"process_code": "save", "save_status": "pending",
                          "index_process_type": "externally_indexed"})
        for kind in ("internally_indexed", "not_indexed"):
            self.assertEqual(plan_update(doc("check"), CHECK, action="save",
                                         index_process_type=kind)["index_process_type"], kind)
        with self.assertRaises(DocumentError):
            plan_update(doc("check"), CHECK, action="save", index_process_type="pending")

    def test_save_with_blank_indexing(self):
        for blank in (None, ""):
            self.assertEqual(plan_update(doc("check"), CHECK, action="save", index_process_type=blank),
                             {"process_code": "save", "save_status": "pending",
                              "index_process_type": None})

    def test_postpone_back_to_check(self):
        self.assertEqual(plan_update(doc("postpone"), ADMIN, action="check"), {"process_code": "check"})
        with self.assertRaises(DocumentError):
            plan_update(doc("postpone"), ADMIN, action="defer")

    def test_postpone_action(self):
        self.assertEqual(plan_update(doc("check"), CHECK, action="postpone"), {"process_code": "postpone"})

    def test_anomaly_flag_and_clear(self):
        self.assertEqual(plan_update(doc("check"), CHECK, action="anomaly", anomaly_comment=" bad scan "),
                         {"anomaly": True, "anomaly_comment": "bad scan"})
        with self.assertRaises(DocumentError):
            plan_update(doc("check"), CHECK, action="anomaly", anomaly_comment=" ")
        self.assertEqual(plan_update(doc("review", anomaly=True), ESCALATE, action="clear_anomaly"),
                         {"anomaly": False, "anomaly_comment": ""})

    def test_curated_only(self):
        self.assertEqual(plan_update(doc("check"), CHECK, curated={"doc_type": ["Vitals"], "filename": "5-1-4"}),
                         {"doc_type": ["Vitals"], "filename": "5-1-4"})
        self.assertEqual(plan_update(doc("check"), CHECK, curated={"language": None}), {"language": []})
        self.assertEqual(plan_update(doc("check"), CHECK), {})

    def test_curated_comments_replace(self):
        # the comments field is curated directly: a curator can correct or clear it
        self.assertEqual(plan_update(doc("check", comments="old"), CHECK,
                                     curated={"comments": "corrected"}),
                         {"comments": "corrected"})
        self.assertEqual(plan_update(doc("check", comments="old"), CHECK,
                                     curated={"comments": ""}),
                         {"comments": ""})
        # no edit at all leaves comments alone
        self.assertEqual(plan_update(doc("check", comments="old"), CHECK), {})

    def test_action_comment_appends_to_curated_edit(self):
        # one request carrying both: the stamp goes after the edited body, so
        # neither the edit nor the stamp is lost
        self.assertEqual(plan_update(doc("check", comments="old"), CHECK, action="review",
                                     curated={"comments": "kept"}, comment="stamp"),
                         {"process_code": "review", "comments": "kept\nstamp"})
        # an edit that clears the comments still takes the stamp
        self.assertEqual(plan_update(doc("check", comments="old"), CHECK,
                                     curated={"comments": ""}, comment="stamp"),
                         {"comments": "stamp"})

    def test_refusals(self):
        cases = [
            (doc("review"), CHECK, {}, DocumentAccessError),                       # not visible
            (doc("check", anomaly=True), REVIEW, {}, DocumentAccessError),         # anomaly hidden
            (doc("check"), [], {}, DocumentAccessError),                           # deactivated
            (doc("check"), CHECK, {"action": "escalate"}, DocumentError),          # wrong step
            (doc("check"), CHECK, {"action": "check"}, DocumentError),
            (doc("check"), CHECK, {"action": "clear_anomaly"}, DocumentError),     # not flagged
            (doc("check"), CHECK, {"action": "duplicate"}, DocumentError),         # not an action
            (doc("check"), CHECK, {"curated": {"process_code": "save"}}, DocumentError),
            (doc("check"), CHECK, {"curated": {"doc_type": "Vitals"}}, DocumentError),
            (doc("check"), CHECK, {"curated": {"filename": 5}}, DocumentError),
            (doc("check"), CHECK, {"curated": ["filename"]}, DocumentError),
            (doc("check"), CHECK, {"comment": 5}, DocumentError),
        ]
        for d, privs, kw, err in cases:
            with self.subTest(doc=d, privs=privs, kw=kw), self.assertRaises(err):
                plan_update(d, privs, **kw)

class FakeDocsDB:
    """Just enough of the Database interface for the /documents operations."""

    def __init__(self, docs):
        self.docs = {d["Id"]: dict(d) for d in docs}
        self.calls = []
        self.locations = {}
        self.pages = {}

    def scan(self, table, limit=100, cursor=None, where=None, sort=None, fields=None):
        self.calls.append(("scan", where, sort, cursor, limit))
        return [self.docs[i] for i in sorted(self.docs)][:limit], None

    def count(self, table, where=None):
        self.calls.append(("count", where))
        return len(self.docs)

    def read(self, table, ids, fields=None):
        store = {"Documents": self.docs, "Locations": self.locations, "Pages": self.pages}[table]
        return [dict(store.get(i, {})) for i in ids]

    def update(self, table, records):
        self.calls.append(("update", records))
        by_url = {d["url"]: d for d in self.docs.values()}
        for r in records:
            by_url[r["url"]].update(r)
        return [by_url[r["url"]]["Id"] for r in records]

    def get_links(self, table, field, record_id):
        return {"locations": [7] if self.locations else [],
                "owning_pages": [9] if self.pages else []}[field]

def rec(record_id, code, anomaly=False, comments=None):
    return {"Id": record_id, "url": f"u{record_id}", "label": f"A/{record_id}",
            "process_code": code, "anomaly": anomaly, "comments": comments,
            "UpdatedAt": None, "CreatedAt": "2026-11-01"}

class OperationsTest(unittest.TestCase):

    def test_list_first_page_counts_later_pages_do_not(self):
        from birddog.documents import list_documents
        db = FakeDocsDB([rec(1, "check"), rec(2, "check")])
        page = list_documents(db, CHECK, sort="last_updated", ascending=False)
        self.assertEqual(page["total"], 2)
        self.assertEqual([d["id"] for d in page["documents"]], [1, 2])
        self.assertEqual(page["documents"][0]["last_updated"], "2026-11-01")
        self.assertEqual(page["documents"][0]["actions"][0], "review")
        self.assertEqual(db.calls[0][2], [("UpdatedAt", False), ("Id", True)])
        db.calls.clear()
        page = list_documents(db, CHECK, cursor="100", limit=1000)
        self.assertIsNone(page["total"])
        self.assertEqual(db.calls, [("scan", list_filter(CHECK), [("seq_label", True), ("Id", True)], "100", 100)])

    def test_update_is_all_or_none(self):
        from birddog.documents import update_documents
        db = FakeDocsDB([rec(1, "check"), rec(2, "review")])
        with self.assertRaises(DocumentAccessError):
            update_documents(db, CHECK, [1, 2], action="review")
        db = FakeDocsDB([rec(1, "check"), rec(2, "save")])
        with self.assertRaises(DocumentError):
            update_documents(db, ADMIN, [1, 2], action="save")
        self.assertFalse([c for c in db.calls if c[0] == "update"])

    def test_update_writes_and_returns_fresh_rows(self):
        from birddog.documents import update_documents
        db = FakeDocsDB([rec(1, "check", comments="old"), rec(2, "check")])
        out = update_documents(db, CHECK, [1, 2, 1], action="review", comment="[stamp] ok")
        self.assertEqual(db.calls[-1], ("update", [
            {"url": "u1", "process_code": "review", "comments": "old\n[stamp] ok"},
            {"url": "u2", "process_code": "review", "comments": "[stamp] ok"}]))
        self.assertEqual([(d["id"], d["process_code"]) for d in out], [(1, "review"), (2, "review")])
        self.assertEqual(out[0]["actions"][0], "escalate")

    def test_update_without_changes_writes_nothing(self):
        from birddog.documents import update_documents
        db = FakeDocsDB([rec(1, "check")])
        update_documents(db, CHECK, [1], comment="  ")
        self.assertFalse([c for c in db.calls if c[0] == "update"])

    def test_bad_ids_and_missing(self):
        from birddog.documents import update_documents, get_document, DocumentNotFound
        db = FakeDocsDB([rec(1, "check")])
        for ids in (None, [], ["1"], [True], 1):
            with self.subTest(ids=ids), self.assertRaises(DocumentError):
                update_documents(db, CHECK, ids, comment="x")
        with self.assertRaises(DocumentNotFound):
            get_document(db, CHECK, 5)

    def test_detail_has_locations_and_owning_pages(self):
        from birddog.documents import get_document
        db = FakeDocsDB([rec(1, "check")])
        db.locations = {7: {"Id": 7, "location_id": "L7", "modern_location_name": "Balta",
                            "region": "Odesa", "c2000_country": "Ukraine"}}
        db.pages = {9: {"Id": 9, "title": "T", "label": "A", "url": "p"}}
        doc = get_document(db, CHECK, 1)
        self.assertEqual(doc["locations"][0]["name"], "Balta")
        self.assertEqual(doc["owning_pages"], [{"title": "T", "label": "A", "url": "p"}])
        with self.assertRaises(DocumentAccessError):
            get_document(FakeDocsDB([rec(1, "save")]), CHECK, 1)

if __name__ == "__main__":
    unittest.main()
