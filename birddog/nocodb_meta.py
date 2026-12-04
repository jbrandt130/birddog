"""
Thin wrappers around the NocoDB v2 meta API (tables, columns, views, filters,
sorts), plus the raw record calls that bootstrap scripts need.

Scripts that change the structure of a base call these instead of building
NocoDB URLs themselves, so moving to a newer NocoDB API only has to touch this
module. They are NocoDB-specific on purpose and are not part of the abstract
Database interface.

Every function takes a NocoDBDatabase as its first argument. Functions that
change tables or columns drop the database's cached table and field ids, so its
ordinary record methods keep working afterwards.
"""

# records per request for the raw record calls; NocoDB Cloud pages at 100
_RECORD_BATCH = 100

def _url(db, path):
    return f"{db._host}/api/v2/meta/{path}"

def _forget_ids(db):
    """Reload the table ids and drop the cached field and view ids."""
    db._table_id_map = db._get_table_id_map()
    db._field_id_map = {}
    db._view_id_map = {}

# ----------------------------------------------------------------------
# tables

def list_tables(db):
    """Tables of the base (not views), each a dict with at least id and title."""
    return [t for t in db._fetch(db._list_tables_url()).get("list", [])
            if t.get("type") == "table"]

def get_table(db, table_id):
    """Table info, including its columns with their colOptions and meta."""
    return db._fetch(_url(db, f"tables/{table_id}"))

def create_table(db, title, columns):
    """Create a table with the given column payloads (see create_column).
    NocoDB adds its own system columns (Id, CreatedAt, ...)."""
    result = db._fetch(db._list_tables_url(), method="POST", retry_read_timeout=False,
                       json={"title": title, "table_name": title, "columns": columns})
    _forget_ids(db)
    return result

# ----------------------------------------------------------------------
# columns

def create_column(db, table_id, payload):
    """Add a column. payload is a NocoDB column definition: title, uidt and,
    depending on the type, colOptions, meta, cdf, or the ids of a link,
    rollup or lookup."""
    result = db._fetch(_url(db, f"tables/{table_id}/columns"), method="POST",
                       json=payload, retry_read_timeout=False)
    _forget_ids(db)
    return result

def get_column(db, column_id):
    return db._fetch(_url(db, f"columns/{column_id}"))

def update_column(db, column_id, payload):
    """PATCH a column. Select options are replaced by payload's colOptions, so
    pass the full column (from get_column) with the changes applied."""
    result = db._fetch(_url(db, f"columns/{column_id}"), method="PATCH", json=payload)
    _forget_ids(db)
    return result

def rename_column(db, column_id, title):
    """Rename a column. This also works for the system column NocoDB adds as the
    reverse side of a self-link, which the UI does not let you rename."""
    return update_column(db, column_id, {"title": title})

def delete_column(db, column_id):
    """Delete a column. Deleting one side of a link deletes the other side too."""
    result = db._fetch(_url(db, f"columns/{column_id}"), method="DELETE")
    _forget_ids(db)
    return result

def set_display_column(db, column_id):
    """Make a column its table's display value (primary value)."""
    return db._fetch(_url(db, f"columns/{column_id}/primary"), method="POST")

# ----------------------------------------------------------------------
# views

def list_views(db, table_id):
    return db._fetch(db._view_info_url(table_id)).get("list", [])

def create_grid_view(db, table_id, title):
    result = db._fetch(_url(db, f"tables/{table_id}/grids"), method="POST",
                       json={"title": title}, retry_read_timeout=False)
    db._view_id_map = {}
    return result

def update_view(db, view_id, payload):
    """PATCH view settings such as title or show_system_fields."""
    result = db._fetch(_url(db, f"views/{view_id}"), method="PATCH", json=payload)
    db._view_id_map = {}
    return result

def list_view_columns(db, view_id):
    """A view's columns: fk_column_id, show, order and, for grids, width."""
    return db._fetch(_url(db, f"views/{view_id}/columns")).get("list", [])

def show_all_columns(db, view_id):
    return db._fetch(_url(db, f"views/{view_id}/show-all"), method="POST")

def hide_all_columns(db, view_id):
    return db._fetch(_url(db, f"views/{view_id}/hide-all"), method="POST")

def update_view_column(db, view_id, view_column_id, payload):
    """Change one column of a view, e.g. {"show": False}. view_column_id is the
    id of the entry from list_view_columns, not the table column's id."""
    return db._fetch(_url(db, f"views/{view_id}/columns/{view_column_id}"),
                     method="PATCH", json=payload)

def update_grid_column(db, view_column_id, payload):
    """Change a grid view column's display, e.g. {"width": "300px"}."""
    return db._fetch(_url(db, f"grid-columns/{view_column_id}"), method="PATCH", json=payload)

# ----------------------------------------------------------------------
# view filters and sorts

def list_view_filters(db, view_id):
    return db._fetch(_url(db, f"views/{view_id}/filters")).get("list", [])

def list_filter_children(db, filter_id):
    """The filters inside a filter group."""
    return db._fetch(_url(db, f"filters/{filter_id}/children")).get("list", [])

def create_view_filter(db, view_id, payload):
    """Add a filter, or a group with "is_group": True. A filter inside a group
    gets the group's id as "fk_parent_id"."""
    return db._fetch(_url(db, f"views/{view_id}/filters"), method="POST",
                     json=payload, retry_read_timeout=False)

def delete_filter(db, filter_id):
    return db._fetch(_url(db, f"filters/{filter_id}"), method="DELETE")

def list_view_sorts(db, view_id):
    return db._fetch(_url(db, f"views/{view_id}/sorts")).get("list", [])

def create_view_sort(db, view_id, column_id, direction):
    return db._fetch(_url(db, f"views/{view_id}/sorts"), method="POST", retry_read_timeout=False,
                     json={"fk_column_id": column_id, "direction": direction})

def delete_sort(db, sort_id):
    return db._fetch(_url(db, f"sorts/{sort_id}"), method="DELETE")

# ----------------------------------------------------------------------
# raw records: no schema normalization, for configuration tables

def count_records(db, table_id):
    data = db._fetch(db._records_url(table_id), params={"limit": 1, "fields": "Id"})
    return (data.get("pageInfo") or {}).get("totalRows", 0)

def list_records(db, table_id, fields=None):
    """All records of a table as NocoDB returns them, in Id order."""
    params = {"limit": _RECORD_BATCH, "offset": 0, "sort": "Id"}
    if fields:
        params["fields"] = ",".join(fields)
    records = []
    while True:
        data = db._fetch(db._records_url(table_id), params=dict(params))
        page = data.get("list", [])
        records.extend(page)
        if not page or (data.get("pageInfo") or {}).get("isLastPage", True):
            return records
        params["offset"] += len(page)

def insert_records(db, table_id, records):
    for i in range(0, len(records), _RECORD_BATCH):
        db._fetch(db._records_url(table_id), method="POST", json=records[i:i + _RECORD_BATCH],
                  retry_read_timeout=False)

def update_records(db, table_id, records):
    """records must each carry "Id"."""
    for i in range(0, len(records), _RECORD_BATCH):
        db._fetch(db._records_url(table_id), method="PATCH", json=records[i:i + _RECORD_BATCH])

def delete_records(db, table_id, ids):
    for i in range(0, len(ids), _RECORD_BATCH):
        db._fetch(db._records_url(table_id), method="DELETE",
                  json=[{"Id": rid} for rid in ids[i:i + _RECORD_BATCH]])
