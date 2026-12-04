import copy
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "utility"))

import initialize_db as I  # noqa: E402


def _spec():
    """A small spec over all the tables: Pages <-> Documents and a Pages self-link,
    with a rollup on each side, a select field and one view."""
    spec = {t: {"table": t, "fields": [{"name": "title", "uidt": "SingleLineText", "display": True}],
                "views": []} for t in I.TABLES}
    spec["Pages"]["fields"] += [
        {"name": "level", "uidt": "SingleSelect",
         "options": [{"title": "fond", "color": "#111111"}, {"title": "case", "color": "#222222"}]},
        {"name": "children", "uidt": "Links", "related": "Pages", "reverse": "parent"},
        {"name": "doc_links", "uidt": "Links", "related": "Documents", "reverse": "owning_pages"},
        {"name": "num_docs", "uidt": "Rollup", "link": "doc_links", "field": "Id", "function": "count"},
    ]
    spec["Documents"]["fields"] += [
        {"name": "anomaly", "uidt": "Checkbox", "default": False},
        {"name": "num_owners", "uidt": "Rollup", "link": "owning_pages", "field": "Id", "function": "count"},
    ]
    spec["Documents"]["views"] = [{"title": "BD:Anomalies", "show_system_fields": False,
                                   "filters": [{"field": "anomaly", "op": "checked", "logical_op": "and"}],
                                   "hidden": ["num_owners"]}]
    spec["Schema"]["records"] = [{"table_name": "Pages", "field_name": "level",
                                  "field_type": "single_select", "key_field": False, "description": "d"}]
    spec["Schema Values"]["records"] = []
    return spec


def _live_columns(spec):
    """NocoDB-style table info for a base that matches spec."""
    info = {t: {"columns": [{"id": f"{t}.Id", "title": "Id", "uidt": "ID", "pk": 1},
                            {"id": f"{t}.CreatedAt", "title": "CreatedAt", "uidt": "CreatedTime", "system": 1}]}
            for t in I.TABLES}
    for table in I.TABLES:
        for f in spec[table]["fields"]:
            if f["uidt"] == "Links":
                junction = f"mm_{table}_{f['name']}"
                related = f["related"]
                info[table]["columns"].append(_link(table, f["name"], related, junction, system=0))
                info[related]["columns"].append(
                    _link(related, f["reverse"], table, junction, system=1 if related == table else 0))
                # the has-many columns NocoDB adds for the junction table
                info[table]["columns"].append({"id": f"{junction}.hm", "title": f"nc_{junction}",
                                               "uidt": "LinkToAnotherRecord", "system": 1,
                                               "colOptions": {"type": "hm"}})
            elif f["uidt"] not in I.COMPUTED_UIDTS:
                column = {"id": f"{table}.{f['name']}", "title": f["name"], "uidt": f["uidt"],
                          "pv": f.get("display")}
                if "options" in f:
                    column["colOptions"] = {"options": [dict(o, order=i + 1) for i, o in enumerate(f["options"])]}
                if "default" in f:
                    column["cdf"] = "true" if f["default"] else "false"
                info[table]["columns"].append(column)
    for table in I.TABLES:
        for f in spec[table]["fields"]:
            if f["uidt"] in I.COMPUTED_UIDTS:
                link = next(c for c in info[table]["columns"] if c["title"] == f["link"])
                related = link["colOptions"]["fk_related_model_id"][2:]
                info[table]["columns"].append({
                    "id": f"{table}.{f['name']}", "title": f["name"], "uidt": f["uidt"],
                    "colOptions": {"fk_relation_column_id": link["id"],
                                   "fk_rollup_column_id": f"{related}.{f['field']}",
                                   "rollup_function": f["function"]}})
    return info


def _link(table, name, related, junction, system):
    return {"id": f"{table}.{name}", "title": name, "uidt": "Links", "system": system,
            "colOptions": {"type": "mm", "fk_mm_model_id": junction, "fk_related_model_id": f"m_{related}"}}


class FakeBase(I.Base):
    """A Base over in-memory table info, views and records."""

    def __init__(self, info, views=None, details=None, records=None):
        self.db = None
        self.info = info
        self.table_ids = {t: f"m_{t}" for t in info}
        self._views = views or {}
        self.details = details or {}
        self._records = records or {}
        self._index()

    def views(self, table):
        return I.managed_views(self._views.get(table, []))

    def all_views(self, table):
        return sorted(self._views.get(table, []), key=I._order)

    def view_details(self, view):
        return self.details[view["id"]]

    def filter_children(self, filter_id):
        return []

    def records(self, table):
        return self._records.get(table, [])


def _matching_base(spec):
    """A FakeBase that matches spec exactly."""
    info = _live_columns(spec)
    views = {t: [{"id": f"all_{t}", "title": "All", "type": 3, "is_default": 1, "order": 1}]
             for t in I.TABLES}
    views["Documents"].append({"id": "v1", "title": "BD:Anomalies", "type": 3, "order": 2})
    # the All views hide the rollups and lookups
    details = {f"all_{t}": ([], [], [{"id": f"vc_{f['name']}", "fk_column_id": f"{t}.{f['name']}", "show": 0}
                                     for f in spec[t]["fields"] if f["uidt"] in I.COMPUTED_UIDTS])
               for t in I.TABLES}
    details["v1"] = (
        [{"id": "f1", "fk_column_id": "Documents.anomaly", "comparison_op": "checked",
          "logical_op": "and", "order": 1}],
        [],
        [{"id": "vc1", "fk_column_id": "Documents.num_owners", "show": 0, "width": "200px"},
         {"id": "vc2", "fk_column_id": "Documents.anomaly", "show": 1, "width": "200px"}])
    records = {"Schema": [dict(spec["Schema"]["records"][0], Id=1, key_field=0)]}
    return FakeBase(info, views, details, records)


def _texts(steps):
    return [s.text for s in steps]


class TestPlan(unittest.TestCase):

    def test_empty_base_creates_everything_in_order(self):
        spec = _spec()
        steps, notes = I.plan(FakeBase({}), spec)
        texts = _texts(steps)
        self.assertEqual(texts[:len(I.TABLES)], [f"create table {t!r} with {1 if t != 'Pages' and t != 'Documents' else 2} fields"
                                                 for t in I.TABLES])
        links = [t for t in texts if t.startswith("link ")]
        self.assertEqual(links, ["link Pages.children <-> Pages.parent (many-to-many)",
                                 "link Pages.doc_links <-> Documents.owning_pages (many-to-many)"])
        # rollups come after the links they count, views and rows last
        self.assertLess(texts.index(links[-1]), texts.index(
            "add Rollup field Documents.num_owners (count of owning_pages.Id)"))
        self.assertIn("create view Documents / 'BD:Anomalies'", texts)
        self.assertEqual(sum(1 for t in texts if t.startswith("set up the default view of ")), len(I.TABLES))
        self.assertEqual(texts[-1], "add 1 Schema rows")
        self.assertEqual(notes, [])

    def test_matching_base_needs_nothing(self):
        spec = _spec()
        steps, notes = I.plan(_matching_base(spec), spec)
        self.assertEqual(_texts(steps), [])
        self.assertEqual(notes, [])

    def test_default_view_becomes_all(self):
        spec = _spec()
        base = _matching_base(spec)
        base._views["Pages"] = [{"id": "vp", "title": "Pages", "type": 3, "order": 1},
                                {"id": "v8", "title": "Mine", "type": 3, "order": 2}]
        base.details["vp"] = ([], [{"fk_column_id": "Pages.level", "direction": "asc"}],
                              [{"id": "vc", "fk_column_id": "Pages.level", "show": 0, "width": "99px"}])
        # widths in All are left alone, and views like Mine are ignored
        self.assertEqual(_texts(I.plan(base, spec)[0]),
                         ["update view Pages / 'All': title, sorts, hidden"])

    def test_unlisted_bd_view_is_reported_and_kept(self):
        spec = _spec()
        base = _matching_base(spec)
        base._views["Pages"].append({"id": "v9", "title": "BD:Old", "type": 3, "order": 9})
        steps, notes = I.plan(base, spec)
        self.assertEqual(_texts(steps), [])
        self.assertEqual(notes, ["view Pages / 'BD:Old' is not in the spec; left as is"])

    def test_extra_field_is_dropped_and_missing_one_added(self):
        spec = _spec()
        base = _matching_base(spec)
        pages = base.info["Pages"]["columns"]
        pages.remove(next(c for c in pages if c["title"] == "level"))
        pages.append({"id": "Pages.junk", "title": "junk", "uidt": "SingleLineText"})
        base._index()
        self.assertEqual(_texts(I.plan(base, spec)[0]),
                         ["add SingleSelect field Pages.level", "drop SingleLineText field Pages.junk"])

    def test_option_and_default_changes_are_updates(self):
        spec = _spec()
        base = _matching_base(spec)
        level = base.column("Pages", "level")
        level["colOptions"]["options"][1]["color"] = "#999999"
        base.column("Documents", "anomaly")["cdf"] = "true"
        self.assertEqual(_texts(I.plan(base, spec)[0]),
                         ["update Pages.level: option colors", "update Documents.anomaly: default"])

    def test_wrong_reverse_name_is_renamed_not_dropped(self):
        spec = _spec()
        base = _matching_base(spec)
        base.column("Documents", "owning_pages")["title"] = "Pages"
        base._index()
        self.assertEqual(
            _texts(I.plan(base, spec)[0]),
            ["rename Documents.Pages to owning_pages (link Pages.doc_links <-> Documents.owning_pages)"])

    def test_link_to_wrong_table_is_recreated_with_its_rollups(self):
        spec = _spec()
        base = _matching_base(spec)
        # doc_links now points at Locations instead of Documents
        doc_links = base.column("Pages", "doc_links")
        doc_links["colOptions"]["fk_related_model_id"] = "m_Locations"
        owning = base.column("Documents", "owning_pages")
        base.info["Documents"]["columns"].remove(owning)
        base.info["Documents"]["columns"].remove(base.column("Documents", "num_owners"))
        base.info["Locations"]["columns"].append(dict(owning, title="Pages", id="Locations.Pages"))
        base._index()
        texts = _texts(I.plan(base, spec)[0])
        self.assertEqual(texts, [
            "drop Rollup field Pages.num_docs",
            "drop link Pages.doc_links <-> Locations.Pages",
            "link Pages.doc_links <-> Documents.owning_pages (many-to-many)",
            "add Rollup field Pages.num_docs (count of doc_links.Id)",
            "add Rollup field Documents.num_owners (count of owning_pages.Id)",
            # the new rollups start out shown, and these views hide them
            "update view Pages / 'All': hidden",
            "update view Documents / 'All': hidden",
            "update view Documents / 'BD:Anomalies': hidden",
        ])

    def test_view_differences_are_named(self):
        spec = _spec()
        base = _matching_base(spec)
        filters, sorts, columns = base.details["v1"]
        base.details["v1"] = ([], sorts, [dict(c, show=1) for c in columns])
        self.assertEqual(_texts(I.plan(base, spec)[0]),
                         ["update view Documents / 'BD:Anomalies': filters, hidden"])

    def test_schema_rows_are_reconciled(self):
        spec = _spec()
        base = _matching_base(spec)
        base._records["Schema"][0]["description"] = "old"
        base._records["Schema"].append({"Id": 2, "table_name": "Pages", "field_name": "junk",
                                        "field_type": "text", "key_field": None, "description": None})
        self.assertEqual(_texts(I.plan(base, spec)[0]),
                         ["delete 1 Schema rows not in the spec", "update 1 Schema rows (level)"])

    def test_system_field_name_in_spec_is_refused(self):
        spec = _spec()
        spec["Pages"]["fields"].append({"name": "CreatedAt", "uidt": "DateTime"})
        with self.assertRaises(I.PlanError):
            I.plan(_matching_base(spec), spec)


class TestDescribe(unittest.TestCase):

    def test_self_link_is_owned_by_the_non_system_side(self):
        spec = _spec()
        links = I.describe_links(_matching_base(spec))
        self.assertIn({"table": "Pages", "name": "children", "related": "Pages", "reverse": "parent"}, links)
        self.assertIn({"table": "Pages", "name": "doc_links", "related": "Documents",
                       "reverse": "owning_pages"}, links)

    def test_fields_round_trip(self):
        spec = _spec()
        base = _matching_base(spec)
        links = I.describe_links(base)
        for table in I.TABLES:
            self.assertEqual(I.describe_fields(base, table, links), spec[table]["fields"], table)

    def test_view_round_trip(self):
        spec = _spec()
        base = _matching_base(spec)
        view = base.views("Documents")[0]
        self.assertEqual(I.describe_view(base, "Documents", view, I.field_names(spec, "Documents")),
                         spec["Documents"]["views"][0])

    def test_filter_groups_nest(self):
        flat = [{"id": "g", "is_group": 1, "logical_op": "or", "order": 1},
                {"id": "a", "fk_parent_id": "g", "fk_column_id": "c1", "comparison_op": "eq",
                 "value": "x", "logical_op": "or", "order": 1},
                {"id": "b", "fk_column_id": "c2", "comparison_op": "blank", "logical_op": "and", "order": 2}]
        self.assertEqual(I.describe_filters(FakeBase({}), flat, {"c1": "level", "c2": "title"}), [
            {"group": True, "logical_op": "or",
             "children": [{"field": "level", "op": "eq", "value": "x", "logical_op": "or"}]},
            {"field": "title", "op": "blank", "logical_op": "and"},
        ])

    def test_normalize_record(self):
        self.assertEqual(I.normalize_record("Schema", {"table_name": "Pages", "field_name": "x",
                                                       "field_type": "text", "key_field": "1"}),
                         {"table_name": "Pages", "field_name": "x", "field_type": "text",
                          "key_field": True, "description": ""})


class TestSpecFiles(unittest.TestCase):

    def _write(self, spec):
        tmp = tempfile.mkdtemp()
        for table, data in spec.items():
            with open(I.spec_path(tmp, table), "w", encoding="utf-8") as f:
                f.write(I.format_json(data))
        return tmp

    def test_format_json_round_trips(self):
        spec = _spec()
        text = I.format_json(spec["Pages"])
        self.assertEqual(json.loads(text), spec["Pages"])
        self.assertIn('    {"name": "title", "uidt": "SingleLineText", "display": true},', text)

    def test_load_spec_accepts_a_good_spec(self):
        spec, errors = I.load_spec(self._write(_spec()))
        self.assertEqual(errors, [])
        self.assertEqual(spec["Schema"]["records"][0]["key_field"], False)

    def test_load_spec_reports_problems(self):
        spec = _spec()
        spec["Pages"]["fields"][1]["display"] = True
        spec["Documents"]["fields"].append(
            {"name": "num_x", "uidt": "Rollup", "link": "nope", "field": "Id", "function": "count"})
        spec["Locations"]["fields"].append({"name": "title", "uidt": "LongText"})
        spec["Pages"]["views"] = [{"title": "All"}]
        _, errors = I.load_spec(self._write(spec))
        self.assertEqual(len(errors), 4, errors)

    def test_checked_in_spec_is_valid(self):
        spec, errors = I.load_spec(I.SPEC_DIR)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(spec), sorted(I.TABLES))


if __name__ == "__main__":
    unittest.main()
