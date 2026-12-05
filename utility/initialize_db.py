#!/usr/bin/env python3
"""
Set up birddog's NocoDB tables on a base, from the checked-in spec in
utility/specs/initialize_db/ (one JSON file per table).

Tables: Schema, Schema Values, Pages, Documents, FTP Site, Locations and
Birddog Users. For each one the script makes the base match the spec:

  - creates the table if it is missing
  - adds missing fields, and fixes fields whose type, select options, default,
    display settings or description differ
  - creates the many-to-many links between the tables (with both sides named),
    and their rollup and lookup fields
  - drops fields the spec does not list
  - gives every table a default view "All" that shows all fields except
    rollups and lookups, with no filters or sorts (the view NocoDB made with the table,
    renamed)
  - creates birddog's own grid views (titles starting with "BD:"), and sets
    their filters, sorts, hidden fields and column widths
  - makes the Schema and Schema Values rows match the spec exactly

Before changing anything it checks that Pages, Documents, FTP Site, Locations
and Birddog Users hold no records, and stops if any of them does: the script
is for setting up a new base, not for migrating one in use. (Use add_field.py
and friends for that.) Schema and Schema Values are configuration, so their
rows are reconciled rather than refused.

The run shows every change it is going to make and asks for the environment
name to be typed back before touching anything. Running it again on a base
that matches the spec changes nothing. If a run is interrupted, run it again.
After applying, it reads the base back and checks that nothing is left to do.

Not managed: column order within the tables and views, column widths in the
"All" views, and other views whose title does not start with "BD:" (they are
left alone and not dumped; a "BD:" view the spec does not list is reported). After setting up a base, add its first user to
Birddog Users.

To change the spec, change a base (normally LOCAL) and dump it again with
--dump, then review the diff before committing. Stop the app before applying
changes: a running app holds the old schema.

Usage (from anywhere; exactly one target is required):
    venv/bin/python utility/initialize_db.py --local
    venv/bin/python utility/initialize_db.py --stage
    venv/bin/python utility/initialize_db.py --prod
    venv/bin/python utility/initialize_db.py --local --base-id p123abc   # another base on that host
    venv/bin/python utility/initialize_db.py --local --dump             # write the spec from LOCAL
"""

import argparse
import json
import logging
import os
import sys
from collections import namedtuple

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)
from birddog import nocodb_meta as meta  # noqa: E402  (no NocoDB connection on import)

SPEC_DIR = os.path.join(REPO_ROOT, "utility", "specs", "initialize_db")
TABLES = ("Schema", "Schema Values", "Pages", "Documents", "FTP Site", "Locations", "Birddog Users")
CONFIG_TABLES = ("Schema", "Schema Values")
DATA_TABLES = tuple(t for t in TABLES if t not in CONFIG_TABLES)
# fields of the configuration rows, and the fields that identify a row
RECORD_FIELDS = {
    "Schema": ("table_name", "field_name", "field_type", "key_field", "description"),
    "Schema Values": ("table_name", "field_name", "field_value", "description"),
}
RECORD_KEYS = {
    "Schema": ("table_name", "field_name"),
    "Schema Values": ("table_name", "field_name", "field_value"),
}
LINK_UIDTS = ("Links", "LinkToAnotherRecord")
COMPUTED_UIDTS = ("Rollup", "Lookup")
SELECT_UIDTS = ("SingleSelect", "MultiSelect")
GRID_VIEW = 3
# only views with titles starting with this are managed
VIEW_PREFIX = "BD:"
# every table's default view: all fields but rollups and lookups, no filters or sorts;
# made by the script, not listed in the spec
ALL_VIEW = "All"
DEFAULT_WIDTH = "200px"
# per-column meta NocoDB keeps for its own bookkeeping
IGNORED_META = ("defaultViewColOrder", "defaultViewColVisibility")

class PlanError(Exception):
    """The base is in a state the script will not change on its own."""

Step = namedtuple("Step", "text run")

# ----------------------------------------------------------------------
# reading the live base

def is_link(column):
    return column["uidt"] in LINK_UIDTS

def is_mm_link(column):
    return is_link(column) and (column.get("colOptions") or {}).get("type") == "mm"

def is_computed(column):
    return column["uidt"] in COMPUTED_UIDTS

def is_hidden_system(column):
    """NocoDB's own columns: Id, CreatedAt, ..., and the has-many columns it
    adds for a link's junction table. The system-flagged reverse side of a
    self-link is not one of them: it is a named link field."""
    return bool(column.get("pk")) or (bool(column.get("system")) and not is_mm_link(column))

def _order(item):
    return item.get("order") or 0

def managed_views(views):
    """The views this script manages (see VIEW_PREFIX), in order."""
    return sorted((v for v in views if v["title"].startswith(VIEW_PREFIX)), key=_order)

class Base:
    """The tables of interest as they are on the base. Call refresh() after a change."""

    def __init__(self, db):
        self.db = db
        self._views = {}
        self.refresh()

    def refresh(self, *titles):
        """Reload the table list and the given tables (all tables if none given)."""
        self.table_ids = {t["title"]: t["id"] for t in meta.list_tables(self.db)}
        if not titles:
            self.info = {}
            self._views = {}
        for title in titles or TABLES:
            self._views.pop(title, None)
            if title in self.table_ids:
                self.info[title] = meta.get_table(self.db, self.table_ids[title])
            else:
                self.info.pop(title, None)
        self._index()

    def _index(self):
        self.table_titles = {v: k for k, v in self.table_ids.items()}
        self.columns_by_id = {c["id"]: (t, c) for t, info in self.info.items()
                              for c in info["columns"]}

    def has(self, table):
        return table in self.info

    def columns(self, table):
        return self.info[table]["columns"] if table in self.info else []

    def column(self, table, title):
        return next((c for c in self.columns(table) if c["title"] == title), None)

    def title_of(self, column_id):
        try:
            return self.columns_by_id[column_id][1]["title"]
        except KeyError:
            raise PlanError(f"column {column_id} is not in any of the tables {', '.join(TABLES)}")

    def related_table(self, link):
        related = self.table_titles.get(link["colOptions"]["fk_related_model_id"])
        if related not in TABLES:
            raise PlanError(f"link {link['title']!r} goes to a table outside {', '.join(TABLES)}")
        return related

    def link_partner(self, link):
        """The other side of a many-to-many link."""
        junction = link["colOptions"]["fk_mm_model_id"]
        for c in self.columns(self.related_table(link)):
            if is_mm_link(c) and c["id"] != link["id"] and c["colOptions"]["fk_mm_model_id"] == junction:
                return c
        raise PlanError(f"link {link['title']!r} has no other side")

    def count(self, table):
        return meta.count_records(self.db, self.table_ids[table])

    def views(self, table):
        """The table's managed views (see VIEW_PREFIX), in order."""
        if table not in self._views:
            views = meta.list_views(self.db, self.table_ids[table]) if self.has(table) else []
            self._views[table] = managed_views(views)
        return self._views[table]

    def all_views(self, table):
        """Every view of the table, in order."""
        if not self.has(table):
            return []
        return sorted(meta.list_views(self.db, self.table_ids[table]), key=_order)

    def view_details(self, view):
        """(filters, sorts, view columns) of a view, as NocoDB lists them."""
        vid = view["id"]
        return (meta.list_view_filters(self.db, vid), meta.list_view_sorts(self.db, vid),
                meta.list_view_columns(self.db, vid))

    def filter_children(self, filter_id):
        return meta.list_filter_children(self.db, filter_id)

    def records(self, table):
        if not self.has(table):
            return []
        return meta.list_records(self.db, self.table_ids[table], ["Id"] + list(RECORD_FIELDS[table]))

# ----------------------------------------------------------------------
# describing live tables in the spec's terms

def _column_meta(column):
    data = column.get("meta") or {}
    if isinstance(data, str):
        data = json.loads(data) if data.strip() else {}
    return {k: v for k, v in data.items() if k not in IGNORED_META}

def _column_default(column):
    cdf = column.get("cdf")
    if cdf is None:
        return None
    if column["uidt"] == "Checkbox":
        return str(cdf).strip("'").lower() in ("1", "true")
    return cdf

def describe_column(base, table, column, renamed=None):
    """Spec form of a plain, rollup or lookup column. renamed maps column ids
    to the names a pending rename gives them."""
    renamed = renamed or {}
    spec = {"name": column["title"], "uidt": column["uidt"]}
    options = column.get("colOptions") or {}
    if column["uidt"] == "Rollup":
        spec["link"] = renamed.get(options["fk_relation_column_id"],
                                   base.title_of(options["fk_relation_column_id"]))
        spec["field"] = base.title_of(options["fk_rollup_column_id"])
        spec["function"] = options["rollup_function"]
    elif column["uidt"] == "Lookup":
        spec["link"] = renamed.get(options["fk_relation_column_id"],
                                   base.title_of(options["fk_relation_column_id"]))
        spec["field"] = base.title_of(options["fk_lookup_column_id"])
    else:
        if column.get("pv"):
            spec["display"] = True
        if column["uidt"] in SELECT_UIDTS:
            spec["options"] = [{"title": o["title"], "color": o.get("color")}
                               for o in sorted(options.get("options", []), key=_order)]
        default = _column_default(column)
        if default is not None:
            spec["default"] = default
    column_meta = _column_meta(column)
    if column_meta:
        spec["meta"] = column_meta
    if column.get("description"):
        spec["description"] = column["description"]
    return spec

def describe_links(base):
    """The many-to-many links among the tables, one entry per link:
    {"table", "name", "related", "reverse"}, owned by the side in the earlier
    table (or, for a self-link, by the side that is not a system column)."""
    sides = {}
    for table in TABLES:
        for position, c in enumerate(base.columns(table)):
            if is_mm_link(c):
                sides.setdefault(c["colOptions"]["fk_mm_model_id"], []).append(
                    (TABLES.index(table), bool(c.get("system")), position, table, c))
    links = []
    for pair in sides.values():
        if len(pair) != 2:
            raise PlanError(f"link {pair[0][4]['title']!r} in {pair[0][3]} goes to a table "
                            f"outside {', '.join(TABLES)}")
        (*_, table, owner), (*_, related, reverse) = sorted(pair, key=lambda s: s[:3])
        links.append({"table": table, "name": owner["title"],
                      "related": related, "reverse": reverse["title"]})
    return links

def describe_fields(base, table, links):
    """The table's fields in the spec's terms, in column order."""
    owners = {(l["table"], l["name"]): l for l in links}
    reverses = {(l["related"], l["reverse"]) for l in links}
    fields = []
    for c in base.columns(table):
        key = (table, c["title"])
        if is_hidden_system(c) or key in reverses:
            continue
        if is_link(c):
            if key not in owners:
                raise PlanError(f"{table}.{c['title']} is not a many-to-many link; "
                                "only those are supported")
            link = owners[key]
            fields.append({"name": c["title"], "uidt": "Links",
                           "related": link["related"], "reverse": link["reverse"]})
        else:
            fields.append(describe_column(base, table, c))
    return fields

def describe_filters(base, flat, titles):
    """Filter tree of a view from NocoDB's list; groups hold their filters in "children"."""
    def convert(items):
        out = []
        for f in sorted(items, key=_order):
            if f.get("is_group"):
                children = [x for x in flat if x.get("fk_parent_id") == f["id"]] \
                    or base.filter_children(f["id"])
                out.append({"group": True, "logical_op": f.get("logical_op"),
                            "children": convert(children)})
                continue
            item = {"field": titles.get(f.get("fk_column_id")), "op": f.get("comparison_op")}
            if f.get("comparison_sub_op"):
                item["sub_op"] = f["comparison_sub_op"]
            if f.get("value") not in (None, ""):
                item["value"] = f["value"]
            item["logical_op"] = f.get("logical_op")
            out.append(item)
        return out
    return convert([x for x in flat if not x.get("fk_parent_id")])

def describe_view(base, table, view, field_names, skip=()):
    """Spec form of a grid view. field_names are the table's fields, in order:
    only their visibility and widths are recorded. Columns whose ids are in skip
    (about to be dropped) are treated as absent."""
    titles = {c["id"]: c["title"] for c in base.columns(table)}
    filters, sorts, view_columns = base.view_details(view)
    spec = {"title": view["title"], "show_system_fields": bool(view.get("show_system_fields"))}
    filters = describe_filters(base, filters, titles)
    if filters:
        spec["filters"] = filters
    sorts = [{"field": titles.get(s["fk_column_id"]), "direction": s["direction"]}
             for s in sorted(sorts, key=_order)]
    if sorts:
        spec["sorts"] = sorts
    shown = {titles.get(vc["fk_column_id"]): vc for vc in view_columns
             if vc["fk_column_id"] not in skip}
    hidden = [n for n in field_names if n in shown and not shown[n].get("show")]
    if hidden:
        spec["hidden"] = hidden
    widths = {n: shown[n]["width"] for n in field_names
              if n in shown and shown[n].get("width") not in (None, DEFAULT_WIDTH)}
    if widths:
        spec["widths"] = widths
    return spec

def normalize_record(table, record):
    row = {}
    for name in RECORD_FIELDS[table]:
        value = record.get(name)
        if name == "key_field":
            value = str(value).lower() in ("1", "true")
        elif value is None:
            value = ""
        row[name] = value
    return row

# ----------------------------------------------------------------------
# the spec

def spec_path(spec_dir, table):
    return os.path.join(spec_dir, table.lower().replace(" ", "_") + ".json")

def spec_links(spec):
    return [{"table": t, "name": f["name"], "related": f["related"], "reverse": f["reverse"]}
            for t in TABLES for f in spec[t]["fields"] if f["uidt"] == "Links"]

def field_names(spec, table):
    """Every field of the table, including the reverse sides of links owned elsewhere."""
    names = [f["name"] for f in spec[table]["fields"]]
    names += [l["reverse"] for l in spec_links(spec) if l["related"] == table]
    return names

def load_spec(spec_dir):
    spec, errors = {}, []
    for table in TABLES:
        path = spec_path(spec_dir, table)
        try:
            with open(path, encoding="utf-8") as f:
                spec[table] = json.load(f)
        except (OSError, ValueError) as err:
            errors.append(f"{path}: {err}")
            continue
        if spec[table].get("table") != table:
            errors.append(f"{path}: table must be {table!r}")
        spec[table].setdefault("fields", [])
        spec[table].setdefault("views", [])
        if table in CONFIG_TABLES:
            spec[table]["records"] = [normalize_record(table, r)
                                      for r in spec[table].get("records", [])]
    if errors:
        return spec, errors
    links = spec_links(spec)
    for link in links:
        if link["related"] not in TABLES:
            errors.append(f"{link['table']}.{link['name']}: related table must be one of {TABLES}")
    if errors:
        return spec, errors
    for table in TABLES:
        names = field_names(spec, table)
        duplicates = sorted({n for n in names if names.count(n) > 1})
        if duplicates:
            errors.append(f"{table}: duplicate field names {duplicates}")
        display = [f["name"] for f in spec[table]["fields"] if f.get("display")]
        if len(display) != 1:
            errors.append(f"{table}: exactly one field needs \"display\": true, not {display}")
        link_names = {l["name"] for l in links if l["table"] == table} | \
                     {l["reverse"] for l in links if l["related"] == table}
        for f in spec[table]["fields"]:
            if f["uidt"] in COMPUTED_UIDTS and f.get("link") not in link_names:
                errors.append(f"{table}.{f['name']}: link {f.get('link')!r} is not a link of {table}")
        views = [v["title"] for v in spec[table]["views"]]
        if len(views) != len(set(views)):
            errors.append(f"{table}: duplicate view titles")
        for title in views:
            if not title.startswith(VIEW_PREFIX):
                errors.append(f"{table}: view {title!r} must start with {VIEW_PREFIX!r}")
    return spec, errors

def format_json(value, indent=0, width=110):
    """JSON with short lists and objects kept on one line, for readable diffs."""
    flat = json.dumps(value, ensure_ascii=False)
    if not isinstance(value, (dict, list)) or not value or len(flat) + indent <= width:
        return flat
    pad = " " * (indent + 2)
    if isinstance(value, dict):
        items = [f"{pad}{json.dumps(k, ensure_ascii=False)}: {format_json(v, indent + 2, width)}"
                 for k, v in value.items()]
        return "{\n" + ",\n".join(items) + "\n" + " " * indent + "}"
    items = [pad + format_json(v, indent + 2, width) for v in value]
    return "[\n" + ",\n".join(items) + "\n" + " " * indent + "]"

def dump(base, spec_dir):
    """Write the spec of the base's tables. Returns the paths written."""
    missing = [t for t in TABLES if not base.has(t)]
    if missing:
        raise PlanError(f"the base has no table {', '.join(map(repr, missing))}")
    links = describe_links(base)
    os.makedirs(spec_dir, exist_ok=True)
    written = []
    for table in TABLES:
        fields = describe_fields(base, table, links)
        names = [f["name"] for f in fields] + [l["reverse"] for l in links if l["related"] == table]
        view_specs = []
        for view in base.views(table):
            if view.get("type") != GRID_VIEW:
                print(f"Skipping {table} view {view['title']!r}: only grid views are supported")
                continue
            view_specs.append(describe_view(base, table, view, names))
        data = {"table": table, "fields": fields, "views": view_specs}
        if table in CONFIG_TABLES:
            data["records"] = [normalize_record(table, r) for r in base.records(table)]
        path = spec_path(spec_dir, table)
        with open(path, "w", encoding="utf-8") as f:
            f.write(format_json(data) + "\n")
        written.append(path)
    return written

# ----------------------------------------------------------------------
# payloads

def _cdf(field):
    default = field["default"]
    if isinstance(default, bool):
        return "true" if default else "false"
    return default

def plain_payload(field):
    payload = {"title": field["name"], "column_name": field["name"], "uidt": field["uidt"]}
    if field.get("display"):
        payload["pv"] = True
    if "options" in field:
        payload["colOptions"] = {"options": [
            dict({"title": o["title"], "order": i + 1}, **({"color": o["color"]} if o.get("color") else {}))
            for i, o in enumerate(field["options"])]}
    if "meta" in field:
        payload["meta"] = field["meta"]
    if "default" in field:
        payload["cdf"] = _cdf(field)
    if field.get("description"):
        payload["description"] = field["description"]
    return payload

def plain_differences(live, want):
    """Names of the settings in which a live plain field differs from the spec."""
    changes = []
    if live["uidt"] != want["uidt"]:
        changes.append(f"type {live['uidt']} -> {want['uidt']}")
    if "options" in want:
        have = live.get("options", [])
        if [o["title"] for o in have] != [o["title"] for o in want["options"]]:
            changes.append("options")
        elif any(w.get("color") and w["color"] != h.get("color")
                 for w, h in zip(want["options"], have)):
            changes.append("option colors")
    if live.get("default") != want.get("default"):
        changes.append("default")
    live_meta = live.get("meta", {})
    if any(live_meta.get(k) != v for k, v in want.get("meta", {}).items()):
        changes.append("settings")
    if (live.get("description") or "") != (want.get("description") or ""):
        changes.append("description")
    return changes

def computed_payload(base, table, field):
    link = base.column(table, field["link"])
    related = base.related_table(link)
    target = base.column(related, field["field"])
    if target is None:
        raise PlanError(f"{table}.{field['name']}: {related} has no field {field['field']!r}")
    payload = {"title": field["name"], "column_name": field["name"], "uidt": field["uidt"],
               "fk_relation_column_id": link["id"]}
    if field["uidt"] == "Rollup":
        payload["fk_rollup_column_id"] = target["id"]
        payload["rollup_function"] = field["function"]
    else:
        payload["fk_lookup_column_id"] = target["id"]
    if "meta" in field:
        payload["meta"] = field["meta"]
    if field.get("description"):
        payload["description"] = field["description"]
    return payload

# ----------------------------------------------------------------------
# applying changes

def create_table(base, table, fields):
    meta.create_table(base.db, table, [plain_payload(f) for f in fields])
    base.refresh(table)

def create_plain(base, table, field):
    meta.create_column(base.db, base.table_ids[table], plain_payload(field))
    base.refresh(table)

def update_plain(base, table, field):
    """Bring a plain column in line with the spec. The table is empty, so a
    type change needs no data conversion."""
    column = base.column(table, field["name"])
    full = meta.get_column(base.db, column["id"])
    if full["uidt"] != field["uidt"]:
        # let NocoDB pick the database type for the new field type
        for key in ("dt", "dtx", "dtxp", "dtxs", "np", "ns", "clen"):
            full.pop(key, None)
        full["uidt"] = field["uidt"]
    if "options" in field:
        existing = {o["title"]: o for o in ((full.get("colOptions") or {}).get("options") or [])}
        options = []
        for i, o in enumerate(field["options"]):
            option = dict(existing.get(o["title"], {}), title=o["title"], order=i + 1)
            if o.get("color"):
                option["color"] = o["color"]
            options.append(option)
        full["colOptions"] = dict(full.get("colOptions") or {}, options=options)
    full["meta"] = dict(_column_meta(full), **field.get("meta", {}))
    full["cdf"] = _cdf(field) if "default" in field else None
    full["description"] = field.get("description") or ""
    meta.update_column(base.db, column["id"], full)
    base.refresh(table)

def set_display(base, table, name):
    meta.set_display_column(base.db, base.column(table, name)["id"])
    base.refresh(table)

def drop_column(base, table, name, column_id):
    meta.delete_column(base.db, column_id)
    base.refresh()

def rename_column(base, table, column_id, title):
    meta.rename_column(base.db, column_id, title)
    base.refresh(table)

def create_link(base, link):
    table, related = link["table"], link["related"]
    table_id, related_id = base.table_ids[table], base.table_ids[related]
    meta.create_column(base.db, table_id, {
        "title": link["name"], "column_name": link["name"], "uidt": "Links",
        "parentId": table_id, "childId": related_id, "type": "mm",
    })
    base.refresh(table, related)
    partner = base.link_partner(base.column(table, link["name"]))
    if partner["title"] != link["reverse"]:
        meta.rename_column(base.db, partner["id"], link["reverse"])
        base.refresh(related)

def create_computed(base, table, field):
    meta.create_column(base.db, base.table_ids[table], computed_payload(base, table, field))
    base.refresh(table)

def find_view(views, view_spec):
    return next((v for v in views if v["title"] == view_spec["title"]), None)

def all_view_spec(spec, table):
    return {"title": ALL_VIEW, "show_system_fields": False, "all_view": True,
            "hidden": [f["name"] for f in spec[table]["fields"] if f["uidt"] in COMPUTED_UIDTS]}

def find_all_view(views, table):
    """The view to use as the table's "All" view: one with that title, or else
    the table's default view (flagged by NocoDB, or named after the table)."""
    return next((v for v in views if v["title"] == ALL_VIEW), None) \
        or next((v for v in views if v.get("is_default")), None) \
        or next((v for v in views if v["title"] == table), None)

def _find_spec_view(base, table, view_spec):
    if view_spec.get("all_view"):
        return find_all_view(base.all_views(table), table)
    return find_view(base.views(table), view_spec)

def delete_filters(base, filters):
    for f in filters:
        if f.get("fk_parent_id"):
            continue
        if f.get("is_group"):
            delete_filters(base, [dict(c, fk_parent_id=None) for c in base.filter_children(f["id"])])
        meta.delete_filter(base.db, f["id"])

def create_filters(base, view_id, items, columns, parent=None):
    for item in items:
        payload = {"logical_op": item.get("logical_op") or "and"}
        if parent:
            payload["fk_parent_id"] = parent
        if item.get("group"):
            group = meta.create_view_filter(base.db, view_id, dict(payload, is_group=True))
            create_filters(base, view_id, item.get("children", []), columns, group["id"])
            continue
        payload["fk_column_id"] = columns[item["field"]]["id"]
        payload["comparison_op"] = item["op"]
        if "sub_op" in item:
            payload["comparison_sub_op"] = item["sub_op"]
        if "value" in item:
            payload["value"] = item["value"]
        meta.create_view_filter(base.db, view_id, payload)

def set_up_view(base, table, view_spec, names):
    """Create the view if needed and make its settings match the spec."""
    db = base.db
    base._views.pop(table, None)
    view = _find_spec_view(base, table, view_spec)
    if view is None:
        view = meta.create_grid_view(db, base.table_ids[table], view_spec["title"])
    elif view["title"] != view_spec["title"]:
        meta.update_view(db, view["id"], {"title": view_spec["title"]})
    if bool(view.get("show_system_fields")) != view_spec.get("show_system_fields", False):
        meta.update_view(db, view["id"], {"show_system_fields": view_spec.get("show_system_fields", False)})
    base._views.pop(table, None)
    columns = {c["title"]: c for c in base.columns(table)}
    titles = {c["id"]: c["title"] for c in base.columns(table)}
    filters, sorts, view_columns = base.view_details(view)
    if describe_filters(base, filters, titles) != view_spec.get("filters", []):
        delete_filters(base, filters)
        create_filters(base, view["id"], view_spec.get("filters", []), columns)
    live_sorts = [{"field": titles.get(s["fk_column_id"]), "direction": s["direction"]}
                  for s in sorted(sorts, key=_order)]
    if live_sorts != view_spec.get("sorts", []):
        for s in sorts:
            meta.delete_sort(db, s["id"])
        for s in view_spec.get("sorts", []):
            meta.create_view_sort(db, view["id"], columns[s["field"]]["id"], s["direction"])
    hidden = set(view_spec.get("hidden", []))
    managed = [vc for vc in view_columns if titles.get(vc["fk_column_id"]) in names]
    wrong = [vc for vc in managed if bool(vc.get("show")) == (titles[vc["fk_column_id"]] in hidden)]
    if len(wrong) > len(managed) // 2:
        # cheaper to flip everything first
        if hidden and len(hidden) > len(managed) // 2:
            meta.hide_all_columns(db, view["id"])
        else:
            meta.show_all_columns(db, view["id"])
        view_columns = meta.list_view_columns(db, view["id"])
        managed = [vc for vc in view_columns if titles.get(vc["fk_column_id"]) in names]
        wrong = [vc for vc in managed if bool(vc.get("show")) == (titles[vc["fk_column_id"]] in hidden)]
    for vc in wrong:
        meta.update_view_column(db, view["id"], vc["id"],
                                {"show": titles[vc["fk_column_id"]] not in hidden})
    widths = view_spec.get("widths", {})
    for vc in ([] if view_spec.get("all_view") else managed):
        want = widths.get(titles[vc["fk_column_id"]], DEFAULT_WIDTH)
        if vc.get("width") not in (None, want) or (vc.get("width") is None and want != DEFAULT_WIDTH):
            meta.update_grid_column(db, vc["id"], {"width": want})
    base._views.pop(table, None)

def insert_rows(base, table, rows):
    meta.insert_records(base.db, base.table_ids[table], rows)

def update_rows(base, table, rows):
    meta.update_records(base.db, base.table_ids[table], rows)

def delete_rows(base, table, ids):
    meta.delete_records(base.db, base.table_ids[table], ids)

# ----------------------------------------------------------------------
# planning

def _call(func, *args):
    return lambda: func(*args)

def plan(base, spec):
    """The changes that make the base match the spec, as (steps, notes). Steps
    are in the order they must run; notes are things left as they are."""
    phases = {name: [] for name in ("tables", "drop computed", "drop links", "plain", "display",
                                    "drop plain", "rename", "links", "computed", "views", "records")}
    notes = []
    links = spec_links(spec)
    drops = {}        # column id -> (table, column) to delete
    renamed = {}      # column id -> new title
    claimed = set()   # column ids whose fate is decided

    def drop(table, column):
        drops[column["id"]] = (table, column)
        claimed.add(column["id"])

    # tables
    for table in TABLES:
        if not base.has(table):
            plain = [f for f in spec[table]["fields"] if f["uidt"] not in LINK_UIDTS + COMPUTED_UIDTS]
            phases["tables"].append(Step(f"create table {table!r} with {len(plain)} fields",
                                         _call(create_table, base, table, plain)))

    # plain fields
    for table in TABLES:
        if not base.has(table):
            continue
        for field in spec[table]["fields"]:
            if field["uidt"] in LINK_UIDTS + COMPUTED_UIDTS:
                continue
            where = f"{table}.{field['name']}"
            column = base.column(table, field["name"])
            if column is not None and is_hidden_system(column):
                raise PlanError(f"{where} is a NocoDB system field; rename the spec's field")
            if column is not None:
                claimed.add(column["id"])
            if column is None or is_link(column) or is_computed(column):
                if column is not None:
                    drop(table, column)
                phases["plain"].append(Step(f"add {field['uidt']} field {where}",
                                            _call(create_plain, base, table, field)))
                continue
            changes = plain_differences(describe_column(base, table, column), field)
            if changes:
                phases["plain"].append(Step(f"update {where}: {', '.join(changes)}",
                                            _call(update_plain, base, table, field)))
        display = next(f["name"] for f in spec[table]["fields"] if f.get("display"))
        current = next((c["title"] for c in base.columns(table) if c.get("pv")), None)
        if current != display:
            phases["display"].append(Step(f"make {table}.{display} the display field",
                                          _call(set_display, base, table, display)))

    # links
    for link in links:
        table, name, related, reverse = link["table"], link["name"], link["related"], link["reverse"]
        text = f"link {table}.{name} <-> {related}.{reverse}"
        owner = base.column(table, name)
        other = base.column(related, reverse)
        if owner is not None and is_mm_link(owner) and base.related_table(owner) == related:
            partner = base.link_partner(owner)
            claimed.update((owner["id"], partner["id"]))
            if partner["title"] != reverse:
                if other is not None and other["id"] != partner["id"]:
                    drop(related, other)
                renamed[partner["id"]] = reverse
                phases["rename"].append(Step(
                    f"rename {related}.{partner['title']} to {reverse} ({text})",
                    _call(rename_column, base, related, partner["id"], reverse)))
            continue
        if owner is None and other is not None and is_mm_link(other) \
                and base.related_table(other) == table:
            partner = base.link_partner(other)
            claimed.update((other["id"], partner["id"]))
            renamed[partner["id"]] = name
            phases["rename"].append(Step(f"rename {table}.{partner['title']} to {name} ({text})",
                                         _call(rename_column, base, table, partner["id"], name)))
            continue
        for t, column in ((table, owner), (related, other)):
            if column is not None:
                drop(t, column)
        phases["links"].append(Step(f"{text} (many-to-many)", _call(create_link, base, link)))

    # fields the spec does not list (computed ones are handled below)
    for table in TABLES:
        names = set(field_names(spec, table))
        for column in base.columns(table):
            if is_hidden_system(column) or column["id"] in claimed or is_computed(column):
                continue
            if renamed.get(column["id"], column["title"]) not in names:
                drop(table, column)

    # links being dropped take their other side with them
    gone = set(drops)
    for table, column in list(drops.values()):
        if is_mm_link(column):
            gone.add(base.link_partner(column)["id"])

    # rollups and lookups
    for table in TABLES:
        wanted = {f["name"]: f for f in spec[table]["fields"] if f["uidt"] in COMPUTED_UIDTS}
        for column in base.columns(table):
            if not is_computed(column) or column["id"] in claimed:
                continue
            field = wanted.get(column["title"])
            depends = (column.get("colOptions") or {}).get("fk_relation_column_id")
            if field is None or depends in gone \
                    or describe_column(base, table, column, renamed) != _comparable(field, column):
                drop(table, column)
            else:
                claimed.add(column["id"])
        for name, field in wanted.items():
            column = base.column(table, name)
            if column is None or column["id"] in drops:
                phases["computed"].append(Step(
                    f"add {field['uidt']} field {table}.{name} ({field.get('function', 'lookup')} "
                    f"of {field['link']}.{field['field']})",
                    _call(create_computed, base, table, field)))

    # emit the drops: computed first, then links (one side each), then plain
    dropped_links = set()
    for column_id, (table, column) in drops.items():
        where = f"{table}.{column['title']}"
        if is_computed(column):
            phases["drop computed"].append(Step(f"drop {column['uidt']} field {where}",
                                                _call(drop_column, base, table, where, column_id)))
        elif is_link(column):
            if column_id in dropped_links:
                continue
            if is_mm_link(column):
                partner = base.link_partner(column)
                dropped_links.add(partner["id"])
                where += f" <-> {base.related_table(column)}.{partner['title']}"
            phases["drop links"].append(Step(f"drop link {where}",
                                             _call(drop_column, base, table, where, column_id)))
        else:
            phases["drop plain"].append(Step(f"drop {column['uidt']} field {where}",
                                             _call(drop_column, base, table, where, column_id)))

    # views: compare as if the columns being dropped were already gone
    gone |= set(drops)
    for table in TABLES:
        names = field_names(spec, table)
        views = base.views(table)
        matched = set()
        for view_spec in [all_view_spec(spec, table)] + spec[table]["views"]:
            title = view_spec["title"]
            view = _find_spec_view(base, table, view_spec)
            if view is None and view_spec.get("all_view") and not base.has(table):
                text = f"set up the default view of {table} as {title!r}: all fields but rollups and lookups"
            elif view is None:
                text = f"create view {table} / {title!r}"
            else:
                matched.add(view["id"])
                if view.get("type") != GRID_VIEW:
                    raise PlanError(f"view {table} / {view['title']!r} is not a grid view")
                live = describe_view(base, table, view, names, gone)
                want = dict(view_spec)
                want.setdefault("show_system_fields", False)
                want.pop("all_view", None)
                keys = ("title", "show_system_fields", "filters", "sorts", "hidden") \
                    + (() if view_spec.get("all_view") else ("widths",))
                parts = [k for k in keys if _view_part(live, k) != _view_part(want, k)]
                if not parts:
                    continue
                text = f"update view {table} / {title!r}: {', '.join(parts)}"
            phases["views"].append(Step(text, _call(set_up_view, base, table, view_spec, names)))
        for view in views:
            if view["id"] not in matched:
                notes.append(f"view {table} / {view['title']!r} is not in the spec; left as is")

    # configuration rows
    for table in CONFIG_TABLES:
        fields, keys = RECORD_FIELDS[table], RECORD_KEYS[table]
        live = {}
        extra = []
        for record in base.records(table):
            row = normalize_record(table, record)
            key = tuple(row[k] for k in keys)
            if key in live:
                extra.append(record["Id"])
            else:
                live[key] = (record["Id"], row)
        adds, updates = [], []
        for row in spec[table]["records"]:
            key = tuple(row[k] for k in keys)
            if key not in live:
                adds.append(row)
                continue
            record_id, have = live.pop(key)
            if have != row:
                updates.append(dict(row, Id=record_id))
        extra += [record_id for record_id, _ in live.values()]
        if extra:
            phases["records"].append(Step(f"delete {len(extra)} {table} rows not in the spec",
                                          _call(delete_rows, base, table, extra)))
        if updates:
            fixed = ", ".join(".".join(r[k] for k in keys[1:]) for r in updates[:5])
            more = f" and {len(updates) - 5} more" if len(updates) > 5 else ""
            phases["records"].append(Step(f"update {len(updates)} {table} rows ({fixed}{more})",
                                          _call(update_rows, base, table, updates)))
        if adds:
            phases["records"].append(Step(f"add {len(adds)} {table} rows",
                                          _call(insert_rows, base, table, adds)))

    steps = [step for steps in phases.values() for step in steps]
    return steps, notes

def _comparable(field, column):
    """The spec field as describe_column would show it: meta compared only on the
    keys the spec sets."""
    want = dict(field)
    live_meta = _column_meta(column)
    want_meta = field.get("meta", {})
    if all(live_meta.get(k) == v for k, v in want_meta.items()):
        if live_meta:
            want["meta"] = live_meta
        else:
            want.pop("meta", None)
    return want

def _view_part(view, key):
    value = view.get(key)
    if key == "hidden":
        return sorted(value or [])
    if key in ("filters", "sorts"):
        return value or []
    if key == "widths":
        return value or {}
    return value

# ----------------------------------------------------------------------

def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Set up birddog's NocoDB tables from the spec.")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--local", dest="env", action="store_const", const="LOCAL",
                        help="local dev base")
    target.add_argument("--stage", dest="env", action="store_const", const="CLOUD_STAGE",
                        help="NocoDB Cloud staging base")
    target.add_argument("--prod", dest="env", action="store_const", const="CLOUD_PROD",
                        help="NocoDB Cloud production base")
    parser.add_argument("--base-id", help="another base on the environment's host, instead of "
                                          "the one in resources/db_config.json")
    parser.add_argument("--dump", action="store_true",
                        help="write the spec from the target base instead of applying it")
    parser.add_argument("--spec-dir", default=SPEC_DIR, help=argparse.SUPPRESS)
    return parser.parse_args(argv)

def connect(env_name, base_id=None):
    """Open the NocoDB backend for env_name (see utility/clear_table.py for why
    the environment and working directory are set up before the import)."""
    os.environ["BIRDDOG_NOCODB_ENV"] = env_name
    os.chdir(REPO_ROOT)
    from birddog.nocodb_database import NocoDBDatabase
    # a base without a Schema table logs a warning: expected here
    logging.getLogger().setLevel(logging.ERROR)
    return NocoDBDatabase(base_id=base_id) if base_id else NocoDBDatabase()

def confirm(env_name):
    try:
        return input(f"Type {env_name} to apply these changes: ").strip() == env_name
    except EOFError:
        return False

def main(argv=None):
    args = parse_args(argv)
    from birddog.abstract_database import ConfigError, FailedIO

    spec = None
    if not args.dump:
        spec, errors = load_spec(args.spec_dir)
        if errors:
            for err in errors:
                print(f"Error: {err}", file=sys.stderr)
            return 1

    try:
        db = connect(args.env, args.base_id)
        print(f"Target: {args.env}" + (f", base {args.base_id}" if args.base_id else ""))
        base = Base(db)
        if args.dump:
            for path in dump(base, args.spec_dir):
                print(f"  wrote {os.path.relpath(path, REPO_ROOT)}")
            print("Done. Review the diff before committing.")
            return 0

        in_use = {t: base.count(t) for t in DATA_TABLES if base.has(t)}
        in_use = {t: n for t, n in in_use.items() if n}
        if in_use:
            for table, count in in_use.items():
                print(f"Error: {table} has {count} record(s)", file=sys.stderr)
            print("This script only sets up bases with empty data tables. "
                  "Nothing was changed.", file=sys.stderr)
            return 1

        steps, notes = plan(base, spec)
        for note in notes:
            print(f"Note: {note}")
        if not steps:
            print("Nothing to do: the base already matches the spec.")
            return 0
        for step in steps:
            print("  " + step.text)
        if not confirm(args.env):
            print("Aborted. Nothing was changed.")
            return 1
        for step in steps:
            step.run()
            print("  done: " + step.text)

        left, _ = plan(Base(db), spec)
        if left:
            print("Error: the base still differs from the spec after applying:", file=sys.stderr)
            for step in left:
                print("  " + step.text, file=sys.stderr)
            return 1
    except ConfigError as err:
        print(f"Configuration error: {err}", file=sys.stderr)
        return 1
    except PlanError as err:
        print(f"Error: {err}\nNothing more was changed.", file=sys.stderr)
        return 1
    except FailedIO as err:
        print(f"\nFailed: {err}\nSome changes may already be applied. "
              "Run again to continue.", file=sys.stderr)
        return 1

    print("Done.")
    return 0

if __name__ == "__main__":
    sys.exit(main())
