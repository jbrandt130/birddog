from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor, as_completed

import json
import mimetypes
import os
import re
import threading
import time
import requests
from urllib.parse import urlparse, parse_qs
from copy import copy
from datetime import datetime

from birddog.abstract_database import (
    Database,
    ConfigError,
    FailedIO,
    SchemaError,
    InvalidFieldName,
    InvalidFieldValue,
    InvalidRecordId,
    InvalidTableName,
    InvalidViewName,
    MissingKey,
    And,
    Or,
    validate_where,
    )
from birddog.fetch import fetch_url, make_session, submit_in_context
from birddog.utility import json_size
from birddog.timer import FunctionTimer

from birddog.log import get_logger, LogService
_logger = get_logger()
timer = FunctionTimer()

_DB_CONFIG_PATH = "resources/db_config.json"

def _load_db_config():
    """
    Select the active NocoDB environment via BIRDDOG_NOCODB_ENV (one of the
    keys in _DB_CONFIG_PATH, e.g. LOCAL / AWS / CLOUD_STAGE / CLOUD_PROD) and
    resolve its settings. Everything except the API token lives in the config
    file; the token itself stays in an environment variable (named by the
    config entry's "api_token_var") so secrets never land in a checked-in file.
    """
    with open(_DB_CONFIG_PATH, encoding="utf8") as f:
        all_config = json.load(f)

    env_name = os.environ.get("BIRDDOG_NOCODB_ENV")
    if not env_name:
        raise ConfigError(
            f"BIRDDOG_NOCODB_ENV is not set. Must be one of: {', '.join(sorted(all_config))}"
        )
    config = all_config.get(env_name)
    if config is None:
        raise ConfigError(
            f"BIRDDOG_NOCODB_ENV={env_name!r} is not a known environment "
            f"(must be one of: {', '.join(sorted(all_config))})"
        )

    api_token_var = config["api_token_var"]
    api_token = os.environ.get(api_token_var)
    if not api_token:
        raise ConfigError(
            f"BIRDDOG_NOCODB_ENV={env_name!r} requires the environment variable "
            f"{api_token_var!r} to hold the NocoDB API token, but it is not set"
        )

    return env_name, config, api_token

_NOCODB_ENV_NAME, _NOCODB_CONFIG, _NOCODB_API_TOKEN = _load_db_config()
_NOCODB_HOST                  = _NOCODB_CONFIG["host"]
_NOCODB_BASE_ID               = _NOCODB_CONFIG["base_id"]
_NOCODB_API_DELAY             = _NOCODB_CONFIG["api_delay"]
_NOCODB_BATCH_SIZE            = _NOCODB_CONFIG["batch_size"]
_NOCODB_EDIT_LINK_BATCH_SIZE  = _NOCODB_CONFIG["edit_link_batch_size"]
# records per v3 write request: NocoDB refuses more ("Maximum 10 entities
# are allowed per request", ERR_MAX_PAYLOAD_LIMIT_EXCEEDED)
_NOCODB_V3_WRITE_BATCH_SIZE   = 10
# max target ids per filtered get_links() request -- keeps the "Id in (...)" filter
# comfortably inside URL length limits and within one 100-row page of results
_GET_LINKS_TARGET_CHUNK_SIZE = 100
# per-request timeout for NocoDB calls; longer than fetch.REQUEST_TIMEOUT because
# NocoDB Cloud can be slow on large batch writes (e.g. big spreadsheet imports)
_NOCODB_TIMEOUT = 30  # seconds
_logger.info(f"Using {_NOCODB_ENV_NAME} nocodb api: {_NOCODB_HOST}")

_WRITE_CHUNK_SIZE               = 500       # max records per reservation window
_WRITE_RESERVATION_INTERVAL     = 30        # seconds a write reservation is held
_WRITE_RESERVATION_TOUCH_INTERVAL = 10       # seconds between reservation renewals while a write is in flight
_WRITE_WAIT_SLEEP               = 0.1       # seconds to sleep before retrying rejected keys

# ----------------------------------------------------------------------
# Data normalization, and encoding

def _iso_date(s):
    """
    Accepts:
      - '21 Aug 2025'
      - '2025-08-21'
      - '2026-02-09 19:54:45+00:00'
      - '2026-02-09T19:54:45+00:00'
    Returns the full datetime string ('YYYY-MM-DD HH:MM:SS[+TZ]') when a time
    component is present, or 'YYYY-MM-DD 00:00:00' for date-only inputs.
    Raises ValueError for unrecognized formats.
    """
    if s is None:
        return None
    if not isinstance(s, str):
        raise TypeError("_iso_date: s must be string")
    s = s.strip()
    if not s:
        return None

    has_time = 'T' in s or (len(s) > 10 and s[10] == ' ')

    # 1. Try full ISO datetime (with optional timezone)
    try:
        dt = datetime.fromisoformat(s)
        if has_time:
            return dt.isoformat(sep=' ')
        else:
            return dt.date().isoformat() + " 00:00:00"
    except Exception:
        pass

    # 2. Try date-only formats
    for fmt in ("%d %b %Y", "%d %B %Y", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(s, fmt).date().isoformat() + " 00:00:00"
        except Exception:
            pass

    # Not a single date (e.g. '1905-1912')
    raise ValueError(f"unrecognized date: {s}")


def _validate_single_select(value, spec):
    return value in spec["values"]

def _validate_multi_select(value, spec):
    if isinstance(value, str):
        value = value.split('/')
    return isinstance(value, (list, tuple)) and all(v in spec["values"] for v in value)

def _validate_date(value, spec):
    try:
        _iso_date(value)
        return True
    except:
        return False

_field_validator = {
    "text": lambda value, spec: True,
    "date": _validate_date,
    "user": lambda value, spec: True,
    "url": lambda value, spec:  True,
    "bool": lambda value, spec: isinstance(value, bool),
    "number": lambda value, spec: isinstance(value, (int, float)),
    "single_select": _validate_single_select,
    "multi_select": _validate_multi_select,
    "json": lambda value, spec: isinstance(value, (dict, list)),
}

def _coerce_bool(value):
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, int):
        if value in (0, 1):
            return bool(value)
        raise ValueError(f"Invalid int for bool: {value}")
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("true", "t", "yes", "y", "1"):
            return True
        if v in ("false", "f", "no", "n", "0"):
            return False
        raise ValueError(f"Invalid str for bool: {value!r}")
    raise TypeError(f"Unsupported type for bool coercion: {type(value).__name__}")

_MULTI_SPLIT_RE = re.compile(r"[,/]+")

def _normalize_multiselect(key, value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [v for v in value]
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return []
        value = [t.strip() for t in _MULTI_SPLIT_RE.split(value)]
        return value
    raise InvalidFieldValue(key, value)

def _normalize_bool(key, value):
    return _coerce_bool(value)

def _normalize_date(key, value):
    try:
        return _iso_date(value)
    except ValueError:
        raise InvalidFieldValue(key, value)

def _normalize_json(key, value):
    # NocoDB returns JSON columns as objects, but SQLite-backed bases can hand
    # back the stored text instead
    if isinstance(value, str):
        if not value.strip():
            return None
        try:
            return json.loads(value)
        except ValueError:
            raise InvalidFieldValue(key, value)
    return value

_field_normalizer = {
    "multi_select": _normalize_multiselect,
    "bool": _normalize_bool,
    "date": _normalize_date,
    "json": _normalize_json,
}

def _normalize_record(table_schema, record):
    # normalize field values after read
    for key, value in copy(record).items():
        field_spec = table_schema["fields"].get(key)
        if field_spec:
            field_type = field_spec.get("type")
            if field_type:
                normalize = _field_normalizer.get(field_type)
                if normalize:
                    record[key] = normalize(key, value)

def _encode_date(value):
    return _iso_date(value)

def _encode_multiselect(value):
    if isinstance(value, str):
        value = value.split('/')
    encoded_value = ",".join(value) if value else None
    return encoded_value

def _encode_json(value):
    return None if value is None else json.dumps(value)

_field_encoder = {
    "date": _encode_date,
    "multi_select": _encode_multiselect,
    "json": _encode_json,
}

def _encode_record(table_schema, record):
    # prepare record for write. only include fields that are explicitly in the schema
    encoded = {}
    for field_name, value in record.items():
        field_spec = table_schema["fields"].get(field_name)
        if field_spec:
            field_type = field_spec.get("type")
            if field_type:
                validator = _field_validator.get(field_type)
                if not validator:
                    raise SchemaError(f"Unsupported type '{field_type}' for field '{field_name}'")
                if value is not None and not validator(value, field_spec):
                    name = field_name
                    if "title" in record and record["title"]:
                        name = f"{field_name} in {record['title']}"
                    raise InvalidFieldValue(name, value)
                encode = _field_encoder.get(field_type)
                if encode:
                    value = encode(value)
                encoded[field_name] = value
    return encoded

# ----------------------------------------------------------------------
# DATABASE TABLE BOOTSTRAPPING UTILITIES

# utility to create new table in db2 matching schema of existing table in db1
# (db1 and db2 can be the same or different)
# note that relational links are not created in the new table

_UIDT_SKIP_LIST = (
    "ID",
    "Links",
    "ForeignKey",
    "Formula",
    "Lookup",
    "LinkToAnotherRecord",
    "Rollup")

def clone_table_schema(db1, table_name1, db2, table_name2):
    table_id1 = db1._table_id(table_name1)
    if db2._valid_table_name(table_name2):
        raise ValueError(f"cannot clone to existing table: {table_name2}")
    info = db1._fetch(db1._table_info_url(table_id1))
    columns = []
    for i, c in enumerate(info["columns"]):
        if not c["system"] and c["uidt"] not in _UIDT_SKIP_LIST:
            spec = {
                "title": c["title"],
                "description": c["description"],
                "uidt": c["uidt"],
            }
            if spec["uidt"] in ("SingleSelect", "MultiSelect"):
                spec["colOptions"] = {
                    "options": [
                        { "title": option["title"], "color": option["color"] }
                        for option in c["colOptions"]["options"]
                    ]
                }
            #_logger.info(f"spec={spec}")
            columns.append(spec)
    create_spec = {
        "title": table_name2,
        "description": info["description"],
        "columns": columns,
    }
    #_logger.info(f"{create_spec}")
    
    db2._fetch(db2._list_tables_url(), json=create_spec, method="POST")
    return create_spec

# copy records from one table to another. does not update links or attachments
# intended for table bootstrapping only

def copy_records(db1, table1, db2, table2):
    cursor = None
    while True:
        records, cursor = db1.scan(table1, cursor=cursor)
        records = db1.encode_records(table1, records)
        db2.write(table2, records, raw=True)
        if not cursor:
            break

# patch a field name, notably the system fields created by nocodb in defining
# relational links (such as parent/child) may need to be renamed this way if
# UI doesn't allow it

def rename_field(db, field_id, new_name):
    url = f"{db._host}/api/v2/meta/columns/{field_id}"
    payload = { "title": new_name }
    db._fetch(url, json=payload, method="PATCH")

def copy_formula_field(db1, table1, field1, db2, table2, field2):
    """
    Copy a Formula field from one table to another, rewriting all field ID
    references in the compiled formula to match the destination table's field IDs.

    The destination table must already exist and have fields with names matching
    every field referenced by the source formula.

    Args:
        db1:    Source NocoDBDatabase instance.
        table1: Name of the source table.
        field1: Name of the formula field to copy from the source table.
        db2:    Destination NocoDBDatabase instance (may be the same as db1).
        table2: Name of the destination table.
        field2: Name to give the new formula field on the destination table.

    Returns:
        The NocoDB API response dict for the newly created column.

    Raises:
        InvalidTableName:  If table1 or table2 does not exist.
        InvalidFieldName:  If field1 is not found or is not a Formula field, or if
                           a referenced field name is missing from the destination table.
        FailedIO:          On any API communication failure.
    """
    # --- 1. Locate the formula field in the source table info ---
    src_info = db1._get_table_info(table1)
    src_col = next(
        (c for c in src_info["columns"] if c["title"] == field1 and c["uidt"] == "Formula"),
        None,
    )
    if src_col is None:
        formula_names = [c["title"] for c in src_info["columns"] if c["uidt"] == "Formula"]
        raise InvalidFieldName(
            f"{table1}.{field1} (not found or not a Formula; "
            f"available formula fields: {formula_names})"
        )

    col_options = src_col.get("colOptions") or {}
    formula_compiled = col_options.get("formula", "")
    formula_raw = (col_options.get("formula_raw") or "").strip()

    # --- 2. Build a reverse map: source field id -> field title ---
    src_id_to_title = {c["id"]: c["title"] for c in src_info["columns"]}

    # --- 3. Build a forward map: field title -> destination field id ---
    dest_info = db2._get_table_info(table2)
    dest_title_to_id = {c["title"]: c["id"] for c in dest_info["columns"]}

    # --- 4. Rewrite {{src_field_id}} -> {{dest_field_id}} in the compiled formula ---
    def _replace_ref(match):
        src_id = match.group(1)
        title = src_id_to_title.get(src_id)
        if title is None:
            raise InvalidFieldName(
                f"Formula in {table1}.{field1} references unknown source field id '{src_id}'"
            )
        dest_id = dest_title_to_id.get(title)
        if dest_id is None:
            raise InvalidFieldName(
                f"Destination table '{table2}' has no field named '{title}' "
                f"(required by formula in {table1}.{field1})"
            )
        return f"{{{{{dest_id}}}}}"

    rewritten_formula = re.sub(r"\{\{([^}]+)\}\}", _replace_ref, formula_compiled)

    # --- 5. POST the new column to the destination table ---
    dest_table_id = db2._table_id(table2)
    url = f"{db2._host}/api/v2/meta/tables/{dest_table_id}/columns"
    payload = {
        "title": field2,
        "uidt": "Formula",
        "formula_raw": formula_raw,   # human-readable expression, re-resolved by NocoDB
        "colOptions": {
            "formula": rewritten_formula,
        },
    }
    if src_col.get("description"):
        payload["description"] = src_col["description"]

    # invalidate the dest table info so it gets updated next time
    db2._field_id_map.pop(table2, None)

    return db2._fetch(url, json=payload, method="POST")

def list_formula_fields(db, table):
    """
    Return a list of column metadata dicts for all Formula fields in the given table.

    Args:
        db:    A NocoDBDatabase instance.
        table: Name of the table to inspect.

    Returns:
        List of column dicts (as returned by the table info API) where uidt == 'Formula'.

    Raises:
        InvalidTableName: If the table does not exist.
    """
    info = db._get_table_info(table)
    return [c["title"] for c in info["columns"] if c["uidt"] == "Formula"]

def list_lookup_fields(db, table):
    """
    Return a list of titles of all Lookup fields in the given table.

    Raises:
        InvalidTableName: If the table does not exist.
    """
    info = db._get_table_info(table)
    return [c["title"] for c in info["columns"] if c["uidt"] == "Lookup"]

def create_lookup_field(db, table_name, field_name, related_column_name, linked_table_name, linked_field_name):
    """
    Create a Lookup field on a table.

    Args:
        db:                   NocoDBDatabase instance.
        table_name:           Name of the table to add the Lookup field to.
        field_name:           Name to give the new Lookup field.
        related_column_name:  Name of the Links field on table_name that defines the relation.
        linked_table_name:    Name of the table the relation points to.
        linked_field_name:    Name of the field on the linked table to look up.

    Returns:
        The NocoDB API response dict for the newly created column.

    Raises:
        InvalidTableName: If any referenced table does not exist.
        InvalidFieldName: If any referenced field cannot be resolved.
        FailedIO:         On any API communication failure.
    """
    relation_col_id = db._field_id(table_name, related_column_name)
    lookup_col_id   = db._field_id(linked_table_name, linked_field_name)

    table_id = db._table_id(table_name)
    url = f"{db._host}/api/v2/meta/tables/{table_id}/columns"
    payload = {
        "title": field_name,
        "uidt": "Lookup",
        "fk_relation_column_id": relation_col_id,
        "fk_lookup_column_id": lookup_col_id,
    }

    db._field_id_map.pop(table_name, None)
    return db._fetch(url, json=payload, method="POST")

# ----------------------------------------------------------------------

class Reserver:
    """
    Tracks timed reservations on arbitrary hashable keys.

    reserve(keys, interval) attempts to reserve each key for `interval` seconds.
    Keys that are already actively reserved are rejected and returned as a list;
    the rest are reserved. Expired reservations are purged on every reserve() call.

    release(keys) removes reservations early (silent for unknown or expired keys).

    Thread-safe.
    """

    def __init__(self):
        self._reservations = {}     # key -> expiry (time.monotonic())
        self._lock = threading.Lock()

    def reserve(self, keys, interval):
        """
        Reserve each key in `keys` for `interval` seconds.

        Returns a list of rejected keys — those with an active reservation held
        by another caller. All non-rejected keys are now reserved by the caller.
        """
        now = time.monotonic()
        expiry = now + interval
        rejected = []

        with self._lock:
            expired = [k for k, exp in self._reservations.items() if exp <= now]
            for k in expired:
                del self._reservations[k]

            for key in keys:
                if key in self._reservations:
                    rejected.append(key)
                else:
                    self._reservations[key] = expiry

        return rejected

    def release(self, keys):
        """Release reservations for the given keys (silent if not reserved)."""
        with self._lock:
            for key in keys:
                self._reservations.pop(key, None)

    def extend(self, keys, interval):
        """
        Renew the expiry of keys currently held by the caller, for `interval` seconds
        from now. Keys not currently reserved (e.g. already released) are left alone
        rather than being re-reserved — same trust model as release().
        """
        now = time.monotonic()
        expiry = now + interval
        with self._lock:
            for key in keys:
                if key in self._reservations:
                    self._reservations[key] = expiry

# ----------------------------------------------------------------------

class NocoDBDatabase(Database):
    def __init__(self, host=_NOCODB_HOST, base_id=_NOCODB_BASE_ID, api_token=None):
        _logger.info(f"creating NocoDBDatabase(host={host}, base_id={base_id}) instance")
        self._verbose = False
        if not api_token:
            api_token = _NOCODB_API_TOKEN
        self._host = host
        self._base_id = base_id
        self._api_token = api_token

        self._session = make_session(host)
        self._session.headers.update(
            {
                "xc-token": api_token,
                "Content-Type": "application/json",
            }
        )
        self._reservers = {}
        self._reservers_lock = threading.Lock()
        self.load_schema()

    def load_schema(self):
        # load the ids for all the tables in the database
        self._table_id_map = self._get_table_id_map()
        # create placeholder for field ids and view ids that are loaded lazily as needed
        self._field_id_map = {}
        self._view_id_map = {}
        # initialize _schema member so that _load_schema_spec can do a scan()
        self._schema = None
        # load the actual schema - requires that the tables
        # "Schema" and "Schema Values" exist
        try:
            self._schema = self._load_schema_spec()
        except SchemaError as err:
            _logger.warning("No schema found for database. Running schema-less.")
            self._schema = None

    def _get_reserver(self, table_name):
        r = self._reservers.get(table_name)
        if r is None:
            with self._reservers_lock:
                r = self._reservers.get(table_name)
                if r is None:
                    _logger.info(f"creating Reserver(table_name={table_name})")
                    r = Reserver()
                    self._reservers[table_name] = r
        return r

    def _records_url(self, table_id):
        return f"{self._host}/api/v2/tables/{table_id}/records"

    def _records_url_v3(self, table_id):
        return f"{self._host}/api/v3/data/{self._base_id}/{table_id}/records"

    def _list_tables_url(self):
        return f"{self._host}/api/v2/meta/bases/{self._base_id}/tables"

    def _table_info_url(self, table_id):
        return f"{self._host}/api/v2/meta/tables/{table_id}"

    def _links_url(self, table_id, link_field_id, record_id):
        return f"{self._host}/api/v2/tables/{table_id}/links/{link_field_id}/records/{record_id}"

    def _view_info_url(self, table_id):
        return f"{self._host}/api/v2/meta/tables/{table_id}/views"

    def _fetch(self, url, params=None, json=None, method="GET", retry_read_timeout=True):
        """
        Centralized NocoDB fetch wrapper.

        Delegates HTTP mechanics (timeouts, retries, semaphore, session pooling) to fetch_url(),
        while preserving legacy behavior:
          - Log response text on 400 and 404
          - Raise FailedIO(...) on any communications / HTTP failure

        Pass retry_read_timeout=False for non-idempotent operations (POST) where a read
        timeout may mean the server already processed the request — retrying would create
        duplicate records. Connection errors are still retried since the request never arrived.
        """
        if self._verbose:
            _logger.info(f"{method}: {url}, params={params}, json={json}")

        try:
            # Use the shared utility (session => connection pooling/keep-alive)
            return fetch_url(
                url,
                params=params,
                send_json=json,
                return_json=True,
                method=method,
                session=self._session,
                headers=getattr(self._session, "headers", None),
                timeout=_NOCODB_TIMEOUT,
                retry_read_timeout=retry_read_timeout,
            )

        except requests.exceptions.HTTPError as err:
            # fetch_url raises HTTPError for non-OK responses (except 404, if you kept that as RuntimeError)
            resp = getattr(err, "response", None)
            if resp is not None and resp.status_code in (400, 404):
                _logger.info(f"_fetch response ({resp.status_code}): {resp.text}")
            raise FailedIO(err) from err

        except RuntimeError as err:
            # If fetch_url maps 404 -> RuntimeError, log the message (ensure it includes body; see note below).
            msg = str(err)
            if "404" in msg:
                _logger.info(f"_fetch response (404): {msg}")
            raise FailedIO(err) from err

        except requests.exceptions.RequestException as err:
            # Covers timeouts, connection errors, etc., that fetch_url may surface directly in some paths.
            raise FailedIO(err) from err

        except Exception as err:
            # Defensive: keep the database layer error surface consistent
            raise FailedIO(err) from err

    def _get_table_id_map(self):
        table_info = self._fetch(self._list_tables_url())
        return {
            item.get("title"): item.get("id")
            for item in table_info.get("list")
            if item["type"] == "table"
        }

    def _get_table_info(self, table_name):
        self._validate_table_name(table_name)
        return self._fetch(self._table_info_url(self._table_id_map.get(table_name)))

    def _get_field_map(self, table_name):
        result = self._field_id_map.get(table_name)
        if result:
            return result
        table_info = self._get_table_info(table_name)
        result = {
            item["title"]: item["id"]
            for item in table_info.get("columns")
            }
        self._field_id_map[table_name] = result
        return result

    def _valid_table_name(self, table_name):
        return table_name in self._table_id_map

    def _validate_table_name(self, table_name):
        if not self._valid_table_name(table_name):
            raise InvalidTableName(table_name)

    def _table_id(self, table_name):
        try:
            return self._table_id_map[table_name]
        except KeyError:
            raise InvalidTableName(table_name)

    def _field_id(self, table_name, field_name):
        self._validate_table_name(table_name)
        field_info = self._get_field_map(table_name)
        try:
            return self._field_id_map[table_name][field_name]
        except KeyError:
            raise InvalidFieldName(f"{table_name}.{field_name}")

    def key_field_name(self, table_name):
        try:
            if not self._schema:
                raise SchemaError("key_field_name: no schema")
            return self._schema.get(table_name, {})["key"]
        except KeyError:
            raise SchemaError(f"Table {table_name} has no key field")

    def _key_field_id(self, table_name):
        return self._field_id(table_name, self.key_field_name(table_name))

    def _load_schema_spec(self):
        schema = dict()
        if "Schema" not in self._table_id_map:
            raise SchemaError("Missing Schema table")
        for record in self.scan_all("Schema"):
            table_spec = schema.get(record["table_name"], dict())
            field_spec = table_spec.get("fields", dict())
            field_spec[record["field_name"]] = {
                "type": record["field_type"],
                "description": record["description"]
            }
            table_spec["fields"] = field_spec
            if _coerce_bool(record.get("key_field", False)):
                table_spec["key"] = record["field_name"]
            schema[record["table_name"]] = table_spec
        if "Schema Values" not in self._table_id_map:
            raise SchemaError("Missing Schema Values table")
        for record in self.scan_all("Schema Values"):
            table_name = record["table_name"]
            if not table_name:
                continue
            table_spec = schema[table_name]
            field_spec = table_spec["fields"][record["field_name"]]
            values = field_spec.get("values", dict())
            values[record["field_value"]] = {
                "description": record["description"]
            }
            field_spec["values"] = values
        return schema

    def _schema_field_type(self, table_name, field_name):
        fields = ((self._schema or {}).get(table_name) or {}).get("fields") or {}
        return (fields.get(field_name) or {}).get("type")

    def _encode_where_spec(self, table_name, where_spec):
        """
        Encode a filter (see abstract_database WHERE_OPS) as a NocoDB v2
        where string. Values may contain commas and balanced parentheses;
        ValueError is raised for values NocoDB cannot express: "~" anywhere,
        commas inside "in" items, and an empty startswith prefix.
        """
        validate_where(where_spec)
        return self._encode_where(table_name, where_spec)[0]

    def _encode_where(self, table_name, where_spec):
        """Return (encoded string, True if it joins several conditions)."""
        if isinstance(where_spec, (And, Or)):
            # NocoDB (2026.10) answers "Invalid filter format" when two
            # parenthesized groups are adjacent, e.g. (a~or b)~and(c~or d),
            # but accepts them with a plain condition in between. So put a
            # neutral condition there: always true for ~and, never for ~or.
            id_field = self._field_id(table_name, "Id")
            spacer = f"({id_field},{'notblank' if where_spec.op == 'and' else 'blank'})"
            parts = []
            previous_group = False
            for condition in where_spec.conditions:
                text, compound = self._encode_where(table_name, condition)
                if compound and previous_group:
                    parts.append(spacer)
                parts.append(f"({text})" if compound else text)
                previous_group = compound
            return f"~{where_spec.op}".join(parts), len(parts) > 1
        if where_spec[1].lower() == "startswith":
            return self._encode_startswith(table_name, where_spec), True
        return self._encode_where_condition(table_name, where_spec), False

    def _encode_startswith(self, table_name, condition):
        """
        A prefix match as a text range: prefix <= value < prefix with its
        last character incremented. Not LIKE "prefix%": NocoDB Cloud
        (2026-11) escapes a "%" in a like value, so that matches nothing
        there, and a like value without "%" means "contains".
        """
        field_name, _, prefix = condition
        prefix = self._encode_where_value(condition, prefix)
        if not prefix or ord(prefix[-1]) >= 0x10FFFF:
            raise ValueError(f"startswith needs a prefix it can bound: {condition!r}")
        upper = prefix[:-1] + chr(ord(prefix[-1]) + 1)
        field_id = self._field_id(table_name, field_name)
        return f"({field_id},gte,{prefix})~and({field_id},lt,{upper})"

    def _encode_where_condition(self, table_name, condition):
        field_name, op, value = condition
        op = op.lower()
        field_id = self._field_id(table_name, field_name)
        if op in ("blank", "notblank"):
            return f"({field_id},{op})"
        if (op in ("eq", "neq") and isinstance(value, bool)
                and self._schema_field_type(table_name, field_name) == "bool"):
            # NocoDB's eq false skips records where the checkbox was never set
            checked = value if op == "eq" else not value
            return f"({field_id},{'checked' if checked else 'notchecked'})"
        if op in ("is", "isnot"):
            value = "null" if value is None else ("true" if value else "false")
        elif op == "in":
            items = [self._encode_where_value(condition, v) for v in value]
            for item in items:
                if "," in item:
                    raise ValueError(f"'in' items cannot contain commas: {condition!r}")
            value = ",".join(items)
        elif op == "has":
            # NocoDB reads a comma in anyof's value as a list of options
            value = self._encode_where_value(condition, value)
            if "," in value:
                raise ValueError(f"'has' option cannot contain commas: {condition!r}")
            op = "anyof"
        else:
            value = self._encode_where_value(condition, value)
        return f"({field_id},{op},{value})"

    def _encode_where_value(self, condition, value):
        if value is None:
            raise ValueError(f"filter value is None (use blank or is): {condition!r}")
        if isinstance(value, bool):
            value = "true" if value else "false"
        value = str(value)
        if "~" in value:
            raise ValueError(f"filter values cannot contain '~': {condition!r}")
        return value

    def _encode_sort_spec(self, table_name, sort_spec):
        if isinstance(sort_spec, str) or (
                isinstance(sort_spec, (list, tuple)) and len(sort_spec) == 2
                and isinstance(sort_spec[1], bool)):
            keys = [sort_spec]
        elif isinstance(sort_spec, (list, tuple)) and sort_spec:
            keys = list(sort_spec)
        else:
            raise ValueError(f"unrecognized sort spec: {sort_spec}")
        encoded = []
        for key in keys:
            if isinstance(key, str):
                field_name, ascending = key, True
            elif isinstance(key, (list, tuple)) and len(key) == 2:
                field_name, ascending = key[0], bool(key[1])
            else:
                raise ValueError(f"unrecognized sort key: {key!r}")
            field_id = self._field_id(table_name, field_name)
            encoded.append(field_id if ascending else f"-{field_id}")
        return ",".join(encoded)

    def _encode_field_spec(self, table_name, fields):
        if isinstance(fields, str):
            fields = [ fields ]
        elif isinstance(fields, (list, tuple)):
            fields = list(fields)
        else:
            raise ValueError(f"unrecognized field spec: {fields}")
        if "Id" not in fields:
            fields.append("Id")
        for field_name in fields:
            # verify field names (will raise if invalid)
            self._field_id(table_name, field_name)
        return ",".join(fields)

    def _validate_key_set(self, table_name, key_set):
        if isinstance(key_set, str):
            key_set = { key_set }
            singleton = True
        else:
            if not isinstance(key_set, set):
                raise TypeError(f"key_set must be string or set of strings")
            if any([not isinstance(k, str) for k in key_set]):
                raise TypeError(f"key_set must be string or set of strings")
            singleton = False
        return key_set, singleton

    def _list_views(self, table_name):
        params = {"offset": 0, "limit": 100}
        url = self._view_info_url(self._table_id(table_name))
        views = {}
        while True:
            data = self._fetch(url, params=params)
            records = data.get("list", []) or []
            for record in records:
                title = record.get("title")
                view_id = record.get("id")
                if title and view_id:
                    views[title] = view_id
            page_info = data.get("pageInfo") or {}
            if not page_info or bool(page_info.get("isLastPage")) or not records:
                break
            params["offset"] += len(records)                
        return views

    def _view_id(self, table_name, view_name):
        view_ids = self._view_id_map.get(table_name)
        if not view_ids:
            # first time for this table - load the view id map
            view_ids = self._view_id_map[table_name] = self._list_views(table_name)
        view_id = view_ids.get(view_name)
        if not view_id:
            # view_name is not defined - refresh list to be sure
            view_ids = self._view_id_map[table_name] = self._list_views(table_name)
            view_id = view_ids.get(view_name)
            if not view_id:
                raise InvalidViewName(view_name)
        return view_id

    def normalize_records(self, table_name, records):
        self._validate_table_name(table_name)
        if not isinstance(records, (list, tuple)):
            raise TypeError("records must be a sequence of dicts")
        if not all([isinstance(record, dict) for record in records]):
            raise TypeError("records must be a sequence of dicts")
        if self._schema:
            table_schema = self._schema[table_name]
            for record in records:
                _normalize_record(table_schema, record)

    def encode_records(self, table_name, records):
        self._validate_table_name(table_name)
        table_schema = self._schema[table_name]
        return [_encode_record(table_schema, record) for record in records]

    def count(self, table_name, where=None, view_name=None):
        """Read the row count from pageInfo.totalRows of a one-record page."""
        params = {"limit": 1, "fields": "Id"}
        if where:
            params["where"] = self._encode_where_spec(table_name, where)
        if view_name:
            params["viewId"] = self._view_id(table_name, view_name)
        data = self._fetch(self._records_url(self._table_id(table_name)), params=params)
        return (data.get("pageInfo") or {})["totalRows"]

    def get_all_ids(self, table_name):
        table_id = self._table_id(table_name)
        offset = 0
        limit = 1000
        url = self._records_url(table_id)
        params = {"offset": offset, "limit": limit, "fields": "Id"}
        ids = []
        while True:
            data = self._fetch(url, params=params)
            records = data.get("list", []) or []
            ids.extend([rec["Id"] for rec in records])
            page_info = data.get("pageInfo") or {}
            if bool(page_info.get("isLastPage")) or not records:
                break
            params["offset"] += len(records)
        return ids

    def _extract_v3_page_cursor(self, next_url):
        """
        Pull the page number out of a v3 'next' URL. Only the page number is
        trusted from NocoDB's returned link -- pageSize, fields, where, and sort
        are re-supplied by the caller on the next scan() call rather than parsed
        out of this URL, both because pageSize is not reliably present in it and
        because the URL has been observed to accumulate stale/duplicate query
        params across pages.
        """
        qs = parse_qs(urlparse(next_url).query)
        page = qs.get("page", [None])[0]
        if page is None or not page.isdigit():
            raise InvalidRecordId(f"Unexpected v3 next cursor: {next_url}")
        return page

    def _flatten_v3_record(self, record):
        """
        Convert a v3 {"id": ..., "id_fields": {...}, "fields": {...}} record into
        a flat dict matching the v2 shape (e.g. {"Id": ..., "url": ..., ...}).
        Any field value that is a list of nested linked-record objects (each of
        the same {"id", "id_fields", "fields"} shape) is reduced to a plain list
        of linked record ids.
        """
        flat = {}
        flat.update(record.get("id_fields") or {})
        for key, value in (record.get("fields") or {}).items():
            flat[key] = self._reduce_link_value(value)
        return flat


    def _reduce_link_value(self, value):
        """
        If value is a list of dicts each matching the nested v3 linked-record
        shape ({"id": ..., ...}), collapse it to a plain list of ids. Any other
        value (scalar, attachment list, multi-select list, etc.) passes through
        unchanged.
        """
        if isinstance(value, list) and value and all(
            isinstance(item, dict) and "id" in item for item in value
        ):
            return [item["id"] for item in value]
        return value

    def scan(self, 
        table_name, 
        limit=100, 
        cursor=None, 
        where=None, 
        view_name=None, 
        sort=None, 
        fields=None, 
        raw=False,
        use_v3=False):
        """
        Page through records of a table without requiring the table key.

        Args:
            table_name:
                Logical table name (must exist in the NocoDB base).

            limit:
                Maximum number of records to return in this call. The backend may
                return fewer records (e.g., last page) but must not return more.

            cursor:
                Opaque paging token returned by a previous call to scan(), or None
                to request the first page. In this implementation the cursor is a
                stringified integer offset.

        Returns:
            (records, next_cursor)
                records:
                    List of record dicts as returned by NocoDB.
                next_cursor:
                    None if there are no more pages, otherwise an opaque token that
                    can be passed back to scan() to retrieve the next page.

        Semantics:
            - scan() is read-only and side-effect free.
            - Record ordering is backend-defined but stable across pages for a given
              traversal.
            - If cursor is invalid (non-integer for this backend), InvalidRecordId
              is raised.

        Errors:
            - InvalidTableName
            - InvalidRecordId
            - FailedIO
        """
        table_id = self._table_id(table_name)

        if use_v3:
            try:
                page = int(cursor) if cursor is not None else 1
            except (TypeError, ValueError):
                raise InvalidRecordId(f"Invalid v3 cursor value: {cursor}")
            url = self._records_url_v3(table_id)
            params = {"page": page, "pageSize": limit}
        else:
            try:
                offset = int(cursor) if cursor is not None else 0
            except (TypeError, ValueError):
                raise InvalidRecordId(f"Invalid v2 cursor value: {cursor}")
            url = self._records_url(table_id)
            params = {"offset": offset, "limit": limit}

        if where:
            params["where"] = self._encode_where_spec(table_name, where)
        if sort:
            params["sort"] = self._encode_sort_spec(table_name, sort)
        if fields:
            params["fields"] = self._encode_field_spec(table_name, fields)
        if view_name:
            params["viewId"] = self._view_id(table_name, view_name)

        with LogService("NocoDB", "scan") as log:
            data = self._fetch(url, params=params)

            if use_v3:
                raw_records = data.get("records", []) or []
                records = [self._flatten_v3_record(r) for r in raw_records]
                next_url = data.get("next")
                next_cursor = self._extract_v3_page_cursor(next_url) if next_url else None
            else:
                records = data.get("list", []) or []
                page_info = data.get("pageInfo") or {}
                if "isLastPage" in page_info:
                    # Trust the server's own verdict. Needed because NocoDB
                    # silently caps the real page size (observed: 100) below
                    # a larger requested `limit`, so comparing len(records)
                    # against `limit` misreads a capped-but-not-final page as
                    # the last one and truncates the scan.
                    is_last = bool(page_info["isLastPage"]) or not records
                else:
                    # No isLastPage to go on; fall back to comparing against
                    # the actual per-page size the server used, if reported,
                    # rather than the requested limit (see above).
                    page_size = page_info.get("pageSize") or limit
                    is_last = not records or len(records) < page_size
                next_cursor = None if is_last else str(offset + len(records))

            if not raw:
                self.normalize_records(table_name, records)

            log.size = json_size(records)
            #_logger.info(f"scan: {table_name}(view={view_name}), {log.size}")
            return records, next_cursor

    @timer.timed
    def lookup(self, table_name, key_set, use_in_clause=True):
        """
        Look up record_id(s) by the table’s key field.

        Args:
            table_name:
                Table name.

            key_set:
                One of:
                - A single key value (str)
                - A set of key values (set[str])
                - A sequence of key values (list[str] or tuple[str])

        Returns:
            - If key_set is a string:
                record_id (str) if found, else None.

            - If key_set is a set:
                dict mapping key -> record_id for all matching keys
                present in the table. Missing keys are omitted.

            - If key_set is a sequence (list or tuple):
                list of record_id values aligned to the input order.
                For each input key:
                  - record_id if found
                  - None if the key is not found
                An empty input sequence returns an empty list.

        Required semantics:
            - Not-found is NOT an error.
            - Missing keys are omitted in dict results and yield None
              in sequence results.

        Errors:
            - InvalidTableName
            - FailedIO
            - TypeError: key_set as a sequence contains non-string elements
            - ValueError: key_set is not a valid key or collection of keys
        """

        if isinstance(key_set, (list, tuple)):
            if not all([isinstance(v, str) for v in key_set]):
                raise TypeError("key_set as sequence must a sequence of all strings")
            key_sequence = key_set
            key_set = set(key_set)
        else:
            key_sequence = None

        table_id = self._table_id(table_name)
        key_field_name = self.key_field_name(table_name)
        key_field_id = self._field_id(table_name, key_field_name)
        id_field_id = self._field_id(table_name, "Id")
        key_set, singleton = self._validate_key_set(table_name, key_set)
        result = dict()
        key_list = list(key_set)
        url = self._records_url(table_id)

        # batch size is limited by nocodb api limits
        _BATCH_SIZE_LIMIT = 1000
        _BATCH_COUNT_LIMIT = 500

        if key_list:
            # build all batches first
            batches = []
            pos = 0
            batch = []
            batch_size = 0
            while pos < len(key_list):
                item = key_list[pos]
                batch.append(item)
                pos += 1
                batch_size += len(item)
                if batch_size >= _BATCH_SIZE_LIMIT or len(batch) >= _BATCH_COUNT_LIMIT:
                    batches.append({"batch": batch, "result": {}})
                    batch = []
                    batch_size = 0
            if batch:
                batches.append({"batch": batch, "result": {}})

            def _do_batch(entry):
                batch = entry["batch"]
                # split batch into keys with commas and those without. Use 'in'
                # clause for all those without since it is faster than 'or'
                # if both, then join them together with 'or'
                if use_in_clause:
                    comma_keys = [k for k in batch if ',' in k]
                    plain_keys  = [k for k in batch if ',' not in k]
                else:
                    comma_keys = batch
                    plain_keys = []
                clauses = []
                if plain_keys:
                    clauses.append(f"({key_field_id},in,{','.join(plain_keys)})")
                if comma_keys:
                    clauses.extend(f"({key_field_id},eq,{k})" for k in comma_keys)
                params = {
                    "fields": f"{id_field_id},{key_field_id}",
                    "where": "~or".join(clauses) if len(clauses) > 1 else clauses[0],
                    "offset": 0,
                }
                while True:
                    data = self._fetch(url, params=params)
                    records = data.get("list", [])
                    for item in records:
                        entry["result"][item[key_field_name]] = item["Id"]
                    page_info = data.get("pageInfo", {})
                    if page_info.get("isLastPage") or not records:
                        return
                    params["offset"] += len(records)

            with LogService("NocoDB", "lookup", size=json_size(list(key_set))):
                _MAX_WORKERS = 5
                _max_workers = min(len(batches), _MAX_WORKERS)
                if len(batches) == 1:
                    _do_batch(batches[0])
                else:
                    with ThreadPoolExecutor(max_workers=_max_workers) as executor:
                        futures = [submit_in_context(executor, _do_batch, entry)
                                   for entry in batches]
                        for future in as_completed(futures):
                            future.result()  # propagate exceptions
                for entry in batches:
                    result.update(entry["result"])

        if singleton:
            return list(result.values())[0] if result else None
        if key_sequence is not None:
            return [result.get(key) for key in key_sequence]
        return result

    def read(self, table_name, record_id, fields=None):
        """
        Read record(s) by record_id.

        Args:
            table_name:
                Table name.

            record_id:
                A single record_id (str) or a sequence of record_ids.

        Returns:
            - If record_id is a string: dict for the record, or {} if not found.
            - If record_id is a sequence: list of dicts in the same order/length,
              using {} for not-found entries.

        Required semantics:
            - Not-found is NOT an error; return {} for that record_id.
            - Batch returns MUST preserve order and length.

        Errors:
            - InvalidTableName
            - InvalidRecordId          (syntactically invalid ID; not "not found")
            - FailedIO
        """
        table_id = self._table_id(table_name)
        id_field_id = self._field_id(table_name, "Id")

        url = self._records_url(table_id)
        if not isinstance(record_id, (list, tuple)):
            record_id = [record_id]
            singleton = True
        else:
            singleton = False

        with LogService("NocoDB", "read") as log:
            batches = [
                record_id[i:i + _NOCODB_BATCH_SIZE]
                for i in range(0, len(record_id), _NOCODB_BATCH_SIZE)
            ]

            def _do_batch(batch):
                clauses = [f"({id_field_id},eq,{rid})" for rid in batch]
                params = {"where": "~or".join(clauses), "limit": len(batch)}
                if fields:
                    params["fields"] = self._encode_field_spec(table_name, fields)
                data = self._fetch(url, params=params)
                return {item["Id"]: item for item in data.get("list", [])}

            result = {}
            _MAX_WORKERS = 5
            if len(batches) == 1:
                result = _do_batch(batches[0])
            elif batches:
                with ThreadPoolExecutor(max_workers=min(len(batches), _MAX_WORKERS)) as executor:
                    futures = [submit_in_context(executor, _do_batch, batch)
                               for batch in batches]
                    for future in as_completed(futures):
                        result.update(future.result())

            result = [result.get(rid, {}) for rid in record_id]
            self.normalize_records(table_name, result)
            log.size = json_size(result)

        if singleton:
            return result[0]
        return result

    def _do_write_patch(self, url, batch, attempts=3):
        """PATCH one batch of records by Id. NocoDB rejects the whole batch if
        any Id no longer exists (deleted since it was looked up), so narrow the
        batch to the Ids that still exist and resend. A PATCH never creates a
        record; each dropped record gets "Id" set to None so callers can tell."""
        remaining = batch
        for _ in range(attempts):
            try:
                self._fetch(url, json=remaining, method="PATCH")
                return
            except FailedIO as err:
                if "ERR_RECORD_NOT_FOUND" not in str(err):
                    raise
            existing = set(self._existing_ids(url, [rec["Id"] for rec in remaining]))
            dropped = [rec for rec in remaining if rec["Id"] not in existing]
            for rec in dropped:
                _logger.info(f"write: record {rec['Id']} was deleted before it could be updated; skipping")
                rec["Id"] = None
            remaining = [rec for rec in remaining if rec["Id"] is not None]
            if not remaining:
                return
        raise FailedIO(f"update kept reporting missing records; still present: "
                       f"{[rec['Id'] for rec in remaining]}")

    def _existing_ids(self, url, ids):
        """The subset of ids that still exist in the table at url."""
        data = self._fetch(url, params={
            "where": f"(Id,in,{','.join(str(i) for i in ids)})",
            "fields": "Id",
            "limit": len(ids),
        })
        return [rec["Id"] for rec in data.get("list") or []]

    def _do_write_post(self, url, batch):
        data = self._fetch(url, json=batch, method="POST", retry_read_timeout=False)
        for j, item in enumerate(data):
            batch[j]["Id"] = item["Id"]

    def _run_write_batched(self, fn, records):
        batches = [records[i:i + _NOCODB_BATCH_SIZE]
                   for i in range(0, len(records), _NOCODB_BATCH_SIZE)]
        _MAX_WORKERS = 5
        if len(batches) == 1:
            fn(batches[0])
        elif batches:
            with ThreadPoolExecutor(max_workers=min(len(batches), _MAX_WORKERS)) as executor:
                futures = [submit_in_context(executor, fn, b) for b in batches]
                for future in as_completed(futures):
                    future.result()

    def _touch_reservation(self, reserver, keys, stop_event):
        """
        Periodically renew a set of key reservations while the guarded lookup/write
        is in flight. Without this, a reservation can expire mid-operation if NocoDB
        is slow (lookup() retries on read timeout can take well over the reservation
        window), letting a second writer reserve the same key and create a duplicate
        record before the first writer finishes.
        """
        while not stop_event.wait(_WRITE_RESERVATION_TOUCH_INTERVAL):
            reserver.extend(keys, _WRITE_RESERVATION_INTERVAL)

    def _write_non_unique(self, table_id, records):
        """POST all records without key-field dedup or reservation (no-key-field tables)."""
        url = self._records_url(table_id)
        with LogService("NocoDB", "write", size=json_size(records)):
            self._run_write_batched(lambda batch: self._do_write_post(url, batch), records)
        return [rec["Id"] for rec in records]

    def _write_unique(self, table_name, table_id, record_dict):
        """
        Write records keyed by the table's key field, using per-key reservations to
        prevent concurrent check-then-create races.

        Processes records in chunks of _WRITE_CHUNK_SIZE. For each chunk, a while
        loop retries any keys that were rejected (already reserved by another writer):
          1. reserve all remaining keys
          2. start a background toucher that renews those reservations every
             _WRITE_RESERVATION_TOUCH_INTERVAL seconds, so a slow/retrying lookup
             or write can't outlive the reservation and let a second writer in
          3. lookup to split existing (PATCH) vs new (POST)
          4. release reservations for existing keys immediately
          5. POST new records; release their reservations in a finally block
          6. PATCH existing records (no reservation needed)
          7. stop the toucher
          8. if rejected keys remain, sleep and repeat with them
        """
        url = self._records_url(table_id)
        reserver = self._get_reserver(table_name)
        all_keys = list(record_dict.keys())

        for chunk_start in range(0, len(all_keys), _WRITE_CHUNK_SIZE):
            chunk = all_keys[chunk_start:chunk_start + _WRITE_CHUNK_SIZE]
            remaining = chunk

            while remaining:
                rejected = reserver.reserve(remaining, _WRITE_RESERVATION_INTERVAL)
                if rejected:
                    _logger.info(f"_write_unique: key collision: {rejected}")
                reserved = [k for k in remaining if k not in set(rejected)]

                if reserved:
                    stop_touch = threading.Event()
                    toucher = threading.Thread(
                        target=self._touch_reservation,
                        args=(reserver, reserved, stop_touch),
                        name="write-reservation-toucher",
                        daemon=True,
                    )
                    toucher.start()
                    try:
                        with LogService("NocoDB", "write", size=json_size([record_dict[k] for k in reserved])):
                            known_key_map = self.lookup(table_name, set(reserved))

                            existing_keys = list(known_key_map.keys())
                            new_keys = [k for k in reserved if k not in known_key_map]

                            for key, record_id in known_key_map.items():
                                record_dict[key]["Id"] = record_id

                            existing_records = [record_dict[k] for k in existing_keys]
                            new_records = [record_dict[k] for k in new_keys]

                            reserver.release(existing_keys)

                            try:
                                self._run_write_batched(lambda batch: self._do_write_post(url, batch), new_records)
                            finally:
                                reserver.release(new_keys)

                            self._run_write_batched(lambda batch: self._do_write_patch(url, batch), existing_records)
                    finally:
                        stop_touch.set()
                        toucher.join(timeout=1)

                remaining = rejected
                if remaining:
                    time.sleep(_WRITE_WAIT_SLEEP)

        return [record_dict[key]["Id"] for key in all_keys]

    @timer.timed
    def write(self, table_name, records, raw=False):
        """
        Create or update record(s) in a table using the table's key field.

        Args:
            table_name:
                Logical table name.

            records:
                Either a single dict (single-record write) or a list/tuple of dicts
                (batch write). Each dict must include the table key field defined in
                the Schema tables (self._schema[table_name]["key"]).

                Partial update semantics:
                    - Only fields present in each record dict are written.
                    - Fields not present are left unchanged.

                Validation semantics:
                    - Field names must exist in the logical schema (Schema tables),
                      unless they are present in the NocoDB column list for the table
                      (to allow system fields such as "Id" when needed).
                    - Field values must satisfy basic type validation based on the
                      Schema field type. For select fields, values must be within the
                      allowed values defined in "Schema Values".

        Returns:
            - If records is a single dict: the record_id (NocoDB "Id") of the written record.
            - If records is a batch: list of record_ids in the same order as input.
            - None in place of a record_id when an existing record was deleted
              between its lookup and its update (the update is skipped).

        Semantics / atomicity:
            - All-or-none for validation errors:
                * The full input (single or batch) is validated before any network
                  calls are made. If validation fails, no write is attempted and an
                  appropriate exception is raised.
            - IO/backend failures:
                * If a network or backend error occurs while applying updates/creates,
                  FailedIO is raised and partial updates MAY have occurred.

        Errors:
            - InvalidTableName
            - MissingKey
            - InvalidFieldName
            - InvalidFieldValue
            - FailedIO
        """
        table_id = self._table_id(table_name)
        try:
            key_field_name = self.key_field_name(table_name)
        except SchemaError:
            # allow for no key field for write - just append records
            key_field_name = None
        if isinstance(records, dict):
            records = [ records ]
            singleton = True
        elif not isinstance(records, (list, tuple)):
            raise TypeError("records must be a single dict or sequence of dicts")
        elif not all([isinstance(record, dict) for record in records]):
            raise TypeError("records must be a single dict or sequence of dicts")
        else:
            singleton = False

        if not raw:
            records = self.encode_records(table_name, records)
        if key_field_name:
            record_dict = {record[key_field_name]: copy(record) for record in records}
            result = self._write_unique(table_name, table_id, record_dict)
        else:
            result = self._write_non_unique(table_id, records)
        if singleton:
            return result[0]
        return result

    @timer.timed
    def update(self, table_name, records, raw=False):
        """
        Update existing record(s) in a table using the table's key field. Unlike
        write(), never creates a record: see the abstract Database.update().
        """
        table_id = self._table_id(table_name)
        key_field_name = self.key_field_name(table_name)   # SchemaError if none
        if isinstance(records, dict):
            records = [records]
            singleton = True
        elif not isinstance(records, (list, tuple)):
            raise TypeError("records must be a single dict or sequence of dicts")
        elif not all(isinstance(record, dict) for record in records):
            raise TypeError("records must be a single dict or sequence of dicts")
        else:
            singleton = False

        if not raw:
            records = self.encode_records(table_name, records)
        record_dict = {record[key_field_name]: copy(record) for record in records}
        with LogService("NocoDB", "update", size=json_size(list(record_dict.values()))):
            known_key_map = self.lookup(table_name, set(record_dict))
            for key, rec in record_dict.items():
                rec["Id"] = known_key_map.get(key)
            missing = [key for key, rec in record_dict.items() if rec["Id"] is None]
            if missing:
                _logger.info(f"update: {table_name}: no record for {len(missing)} key(s), "
                             f"skipping: {missing[:5]}{'...' if len(missing) > 5 else ''}")
            existing_records = [rec for rec in record_dict.values() if rec["Id"] is not None]
            url = self._records_url(table_id)
            self._run_write_batched(lambda batch: self._do_write_patch(url, batch), existing_records)
        result = [record_dict[record[key_field_name]]["Id"] for record in records]
        if singleton:
            return result[0]
        return result

    def delete(self, table_name, record_id):
        """
        Delete record(s) from a table by record_id (NocoDB "Id").

        Args:
            table_name:
                Logical table name.

            record_id:
                A single record_id (str/int) or a list/tuple of record_ids.

        Returns:
            Total number of records deleted (as reported by the backend). Deleting a
            non-existent record is not treated as an error; the backend may return
            fewer deletions than requested.

        Semantics / atomicity:
            - The implementation issues one or more batch DELETE requests to NocoDB.
            - NocoDB rejects a whole batch if any of its ids is missing. That happens
              both for ids that never existed and when fetch_url retries a DELETE
              whose response timed out after the server had already deleted the
              batch. Either way the batch is narrowed to the ids that still exist
              and sent again; records removed by the lost attempt aren't counted.
            - On FailedIO, partial deletions may have occurred.

        Errors:
            - InvalidTableName
            - FailedIO
        """
        table_id = self._table_id(table_name)
        url = self._records_url(table_id)
        if not isinstance(record_id, (list, tuple)):
            record_id = [record_id]
        count = 0
        with LogService("NocoDB", "delete", size=json_size(record_id)):
            for i in range(0, len(record_id), _NOCODB_BATCH_SIZE):
                count += self._delete_batch(url, record_id[i:i + _NOCODB_BATCH_SIZE])
        return count

    def _delete_batch(self, url, ids, attempts=3):
        """DELETE one batch of ids, narrowing it to the ids that still exist
        whenever NocoDB rejects it for a missing record (see delete())."""
        for _ in range(attempts):
            try:
                return len(self._fetch(url, json=[{"Id": i} for i in ids], method="DELETE"))
            except FailedIO as err:
                if "ERR_RECORD_NOT_FOUND" not in str(err):
                    raise
            ids = self._existing_ids(url, ids)
            if not ids:
                return 0
        raise FailedIO(f"delete kept reporting missing records; still present: {ids}")

    def _edit_link(self, table_name, link_field, source_record, target_records, method):
        table_id = self._table_id(table_name)
        link_field_id = self._field_id(table_name, link_field)
        url = self._links_url(table_id, link_field_id, source_record)
        with LogService("NocoDB", "edit_links", size=json_size(target_records)):
            if isinstance(target_records, (list, tuple)):
                # ensure no duplicate target ids
                target_records = list(set(target_records))
                for i in range(0, len(target_records), _NOCODB_EDIT_LINK_BATCH_SIZE):
                    batch = target_records[i:i + _NOCODB_EDIT_LINK_BATCH_SIZE]
                    payload = [{"Id": value} for value in batch]
                    self._fetch(url, json=payload, method=method)
            else:
                payload = [{"Id": target_records}]
                self._fetch(url, json=payload, method=method)

    @timer.timed
    def create_links(self, table_name, link_field, source_record, target_records):
        """
        Create relation link(s) from a source record to one or more target records.

        Args:
            table_name:
                Logical name of the source table that owns the relation field.

            link_field:
                Name of the relation field on the source table (must correspond to a
                NocoDB link-type column).

            source_record:
                Record_id ("Id") of the source record.

            target_records:
                Either a single target record_id or a list/tuple of target record_ids.

        Semantics:
            - Adds the specified target link(s) to the relation.
            - Should be idempotent if the backend ignores duplicates (NocoDB typically does).

        Errors:
            - InvalidTableName
            - InvalidFieldName
            - FailedIO
        """
        self._edit_link(
            table_name, link_field, source_record, target_records,
            "POST")

    @timer.timed
    def set_links(self, table_name, link_field, links):
        """
        Replace the whole link set of many source records, in bulk: one v3
        PATCH per 10 source records (NocoDB's limit), where create_links()
        needs a request per source record. Links a source record had to anything not
        listed are REMOVED (the v3 API replaces a link field's value), so use
        create_links() to add to a record that may already have links.

        Args:
            links: {source record_id: list of target record_ids}

        Errors:
            - InvalidTableName
            - InvalidFieldName
            - FailedIO
        """
        table_id = self._table_id(table_name)
        self._field_id(table_name, link_field)   # InvalidFieldName for a bad field
        url = self._records_url_v3(table_id)
        items = [(source, sorted(set(targets))) for source, targets in links.items()]
        with LogService("NocoDB", "set_links", size=sum(len(t) for _, t in items)):
            for i in range(0, len(items), _NOCODB_V3_WRITE_BATCH_SIZE):
                payload = [{"id": source, "fields": {link_field: [{"id": t} for t in targets]}}
                           for source, targets in items[i:i + _NOCODB_V3_WRITE_BATCH_SIZE]]
                self._fetch(url, json=payload, method="PATCH")

    def delete_links(self, table_name, link_field, source_record, target_records):
        """
        Remove relation link(s) from a source record to one or more target records.

        Args:
            table_name:
                Logical name of the source table that owns the relation field.

            link_field:
                Name of the relation field on the source table.

            source_record:
                Record_id ("Id") of the source record.

            target_records:
                Either a single target record_id or a list/tuple of target record_ids.

        Semantics:
            - Removes the specified target link(s) if they exist.
            - Idempotent: if a link does not exist, no error is raised (backend behavior).

        Errors:
            - InvalidTableName
            - InvalidFieldName
            - FailedIO
        """
        self._edit_link(
            table_name, link_field, source_record, target_records,
            "DELETE")

    def scan_links(self, table_name, link_field, source_record, limit=100, cursor=None, target_ids=None):
        """
        Page through linked target record_ids for a relation field on a source record.

        Args:
            table_name:
                Logical name of the source table that owns the relation field.

            link_field:
                Name of the relation field on the source table.

            source_record:
                Record_id ("Id") of the source record.

            limit:
                Maximum number of linked record_ids to return in this call.

            cursor:
                Opaque paging token returned by a previous call to scan_links(), or
                None to request the first page. In this implementation the cursor is
                a stringified integer offset.

            target_ids:
                Optional collection of target record_ids. If given, only links to
                those targets are returned (server-side "Id in (...)" filter). The
                caller is responsible for keeping the collection small enough to fit
                in a request URL -- see get_links(), which chunks it.

        Returns:
            (link_ids, next_cursor)
                link_ids:
                    List of linked target record_ids.
                next_cursor:
                    None if there are no more pages, otherwise an opaque token that
                    can be passed back to scan_links() to retrieve the next page.

        Semantics:
            - scan_links() is read-only and side-effect free.
            - If cursor is invalid (non-integer for this backend), InvalidRecordId
              is raised.
            - Supports both paged and non-paged NocoDB responses:
                * If NocoDB returns a paged payload with "list" and "pageInfo", a
                  single page of links is returned.
                * If NocoDB returns a singular object with an "Id", that single Id
                  is returned on the first page only.
            - An out-of-range offset (offset >= total linked records) is treated
              as an empty last page rather than an error, since some NocoDB
              backends (cloud) reject it with HTTP 422 ERR_INVALID_OFFSET_VALUE
              instead of returning an empty list.

        Errors:
            - InvalidTableName
            - InvalidFieldName
            - InvalidRecordId
            - FailedIO
        """
        table_id = self._table_id(table_name)
        link_field_id = self._field_id(table_name, link_field)

        try:
            offset = int(cursor) if cursor is not None else 0
        except (TypeError, ValueError):
            raise InvalidRecordId(f"Invalid cursor value: {cursor}")

        url = self._links_url(table_id, link_field_id, source_record)
        params = {
            "offset": offset,
            "limit": limit,
        }
        if target_ids is not None:
            params["where"] = f"(Id,in,{','.join(str(i) for i in target_ids)})"

        with LogService("NocoDB", "scan_links") as log:
            try:
                response = self._fetch(url, params=params, method="GET")
            except FailedIO as err:
                # NocoDB Cloud rejects offset >= totalRows with HTTP 422
                # ERR_INVALID_OFFSET_VALUE instead of returning an empty page
                # (older self-hosted versions do the latter). This can happen
                # even on a cursor we computed ourselves, e.g. if NocoDB
                # reports isLastPage=False on what turns out to be an exact
                # last full page, or a record was unlinked concurrently
                # between the count and this fetch. Either way, "offset past
                # the end" means no more records -- treat it as such rather
                # than surfacing a fatal error.
                cause = err.__cause__
                resp = getattr(cause, "response", None)
                if resp is not None and resp.status_code == 422 and "ERR_INVALID_OFFSET_VALUE" in (resp.text or ""):
                    return [], None
                raise
            log.size = json_size(response)

            page_info = response.get("pageInfo")
            if page_info:
                link_ids = [item["Id"] for item in response.get("list", []) or []]
                is_last = bool(page_info.get("isLastPage")) or not link_ids or len(link_ids) < limit
                next_cursor = None if is_last else str(offset + len(link_ids))
                return link_ids, next_cursor

            # Non-paged fallback: some NocoDB responses may return a singular object.
            link_id = response.get("Id")
            if link_id:
                if offset > 0:
                    return [], None
                return [link_id], None

            return [], None


    def get_links(self, table_name, link_field, source_record, target_ids=None):
        """
        Retrieve all linked target record_ids for a relation field on a source record.

        Args:
            table_name:
                Logical name of the source table that owns the relation field.

            link_field:
                Name of the relation field on the source table.

            source_record:
                Record_id ("Id") of the source record.

            target_ids:
                Optional collection of target record_ids. If given, only the subset of
                those targets that are currently linked is returned, instead of the
                full link set. Use this for "which of these are already linked?"
                checks against a high-fanout source record (e.g. an opis page with
                thousands of children), where fetching the full set costs one request
                per 100 links.

        Returns:
            A list of linked target record_ids (restricted to target_ids, if given).
            If no links exist, returns an empty list.

        Semantics:
            - Eagerly retrieves all pages of links by calling scan_links().
            - For large fanout relations, callers that do not need the full link set
              should prefer scan_links() or pass target_ids.

        Errors:
            - InvalidTableName
            - InvalidFieldName
            - FailedIO
        """
        if target_ids is None:
            chunks = [None]
        else:
            target_ids = list(set(target_ids))
            chunks = [
                target_ids[i:i + _GET_LINKS_TARGET_CHUNK_SIZE]
                for i in range(0, len(target_ids), _GET_LINKS_TARGET_CHUNK_SIZE)
            ]

        result = []
        with LogService("NocoDB", "get_links") as log:
            log.size = 0
            for chunk in chunks:
                cursor = None
                while True:
                    page, cursor = self.scan_links(
                        table_name,
                        link_field,
                        source_record,
                        cursor=cursor,
                        target_ids=chunk,
                    )
                    log.size += json_size(page)
                    result.extend(page)
                    if not cursor:
                        break
        return result

    def _upload_files(self, file_paths):
        """
        Upload one or more files via /api/v2/storage/upload.

        Args:
            file_paths: str or iterable of str

        Returns:
            Flat list of NocoDB file objects suitable for attachment fields.
        """
        if isinstance(file_paths, (str, os.PathLike)):
            file_paths = [file_paths]

        if not isinstance(file_paths, (list, tuple)) or not file_paths:
            raise ValueError("file_paths must be a path or non-empty list/tuple of paths")

        upload_url = f"{self._host}/api/v2/storage/upload"
        headers = {"xc-token": self._api_token}

        uploaded = []

        for file_path in file_paths:
            if not os.path.isfile(file_path):
                raise FileNotFoundError(file_path)

            basename = os.path.basename(file_path)
            name_root, ext = os.path.splitext(basename)
            safe_root = "".join(ch if ch.isascii() else "_" for ch in name_root)
            safe_name = (safe_root or "upload") + ext

            mime = mimetypes.guess_type(basename)[0] or "application/octet-stream"

            with open(file_path, "rb") as f:
                files = {"file": (safe_name, f, mime)}
                resp = requests.post(
                    upload_url,
                    headers=headers,
                    files=files,
                    timeout=30,
                )

            if resp.status_code != 200:
                raise RuntimeError(f"Upload failed {resp.status_code}: {resp.text}")

            data = resp.json()
            if not isinstance(data, list) or not data:
                raise RuntimeError(f"Unexpected upload response for {file_path}: {data!r}")

            uploaded.extend(data)

        return uploaded

    def set_attachments(self, table_name, record_id, attachment_field, file_paths):
        """
        Replace the contents of an attachment field with one or more files.

        Semantics:
          - Uploads all provided files
          - Replaces the attachment field entirely
          - Does NOT preserve existing attachments
        """
        table_id = self._table_id(table_name)
        uploaded = self._upload_files(file_paths)

        url = self._records_url(table_id)
        payload = [{
            "Id": record_id,
            attachment_field: uploaded,  # must be a list
        }]
        self._fetch(url, json=payload, method="PATCH")

    def clear_attachments(self, table_name, record_id, attachment_field):
        """
        Clear (remove) all files from an attachment field.

        Semantics:
          - Replaces the attachment field with an empty list
          - Does NOT delete files from NocoDB storage
        """
        table_id = self._table_id(table_name)

        url = self._records_url(table_id)
        payload = [{
            "Id": record_id,
            attachment_field: [],
        }]
        self._fetch(url, json=payload, method="PATCH")

