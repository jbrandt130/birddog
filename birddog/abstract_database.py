# ---------------------------------------------------------------------------
# Error hierarchy
# ---------------------------------------------------------------------------

class DatabaseError(Exception):
    """Base class for all database-related errors."""

class InvalidTableName(DatabaseError):
    """Table name is unknown or not configured."""

class InvalidRecordId(DatabaseError):
    """
    Record ID is syntactically invalid for this backend.

    Note: a *valid* record_id that simply does not exist is NOT an error;
    read() and lookup() handle that as "not found" (empty dict / None).
    """

class SchemaError(DatabaseError):
    """Invalid Schema configuration"""

class InvalidFieldName(DatabaseError):
    """Field name does not exist in the table schema."""

class InvalidFieldValue(DatabaseError):
    """
    Field value fails local validation:

    - wrong type (e.g., string where number is required)
    - not in allowed choices for single_select / multi_select
    - violates a simple local constraint (nullable=False and value is None, etc.)

    These errors are detected before any writes are attempted.
    """
    def __init__(self, field, value):
        self.field = field
        self.value = value
        super().__init__(f"{field}: {value}")

class InvalidViewName(DatabaseError):
    """Named view for given table is unknown."""

class MissingKey(DatabaseError):
    """
    Payload for write() is missing the table's key field.

    The key field name is describe_table(table).key.
    """

class FailedIO(DatabaseError):
    """
    Underlying IO / backend failure:

    - network error
    - remote HTTP error (4xx/5xx)
    - database connection/transaction error
    - storage failure, etc.

    After FailedIO, the final state of the affected records MAY be partial or
    unknown depending on the backend. See method docstrings for details.
    """

class ConfigError(DatabaseError):
    """
    Database configuration is missing or invalid: the selected environment is
    unset/unknown, or the environment variable naming the API token is unset.
    """

# ---------------------------------------------------------------------------
# Filter conditions (the `where` argument of scan() and count())
# ---------------------------------------------------------------------------
#
# A filter is either a single condition or a group:
#
#     condition: (field_name, op, value)    a 3-tuple
#     group:     And(f1, f2, ...) or Or(f1, f2, ...), where each f is a filter
#
# Groups nest. Ops (WHERE_OPS):
#
#     eq, neq          equal / not equal. On a bool field, ("f", "eq", False)
#                      also matches records where f was never set.
#     lt, le, gt, ge   ordered comparisons
#     in               value is a list or tuple; matches any of its items
#     is, isnot        value is None, True or False
#     startswith       text prefix, case as stored
#     blank, notblank  null or empty text; value must be None
#     has              a multi-select field includes this one option (a string)
#
# System fields Id, CreatedAt and UpdatedAt can be used in filters and sorts.
# A backend raises ValueError for a filter it cannot express (see the
# backend's docs for the values it rejects).

WHERE_OPS = ("eq", "neq", "lt", "le", "gt", "ge", "in", "is", "isnot",
             "startswith", "blank", "notblank", "has")

class _WhereGroup:
    op = None

    def __init__(self, *conditions):
        if not conditions:
            raise ValueError(f"{type(self).__name__}() needs at least one condition")
        for c in conditions:
            validate_where(c)
        self.conditions = conditions

    def __eq__(self, other):
        return type(self) is type(other) and self.conditions == other.conditions

    def __hash__(self):
        return hash((type(self).__name__, self.conditions))

    def __repr__(self):
        return f"{type(self).__name__}{self.conditions!r}"

class And(_WhereGroup):
    """All of the conditions match."""
    op = "and"

class Or(_WhereGroup):
    """At least one of the conditions matches."""
    op = "or"

def validate_where(where):
    """
    Check the shape of a filter: groups, 3-tuples and known ops. Raises
    ValueError naming the offending part. Field names and values are left
    to the backend.
    """
    if isinstance(where, _WhereGroup):
        return   # its conditions were checked when it was built
    if not isinstance(where, tuple) or len(where) != 3:
        raise ValueError(f"filter must be And, Or or a (field, op, value) tuple: {where!r}")
    field_name, op, value = where
    if not isinstance(field_name, str) or not field_name:
        raise ValueError(f"filter field name must be a non-empty string: {where!r}")
    if not isinstance(op, str) or op.lower() not in WHERE_OPS:
        raise ValueError(f"unrecognized filter op {op!r} in {where!r}")
    op = op.lower()
    if op == "in" and not isinstance(value, (list, tuple)):
        raise ValueError(f"operand for 'in' must be a list or tuple: {where!r}")
    if op in ("blank", "notblank") and value is not None:
        raise ValueError(f"operand for {op!r} must be None: {where!r}")
    if op in ("is", "isnot") and value not in (None, True, False):
        raise ValueError(f"operand for {op!r} must be None, True or False: {where!r}")
    if op == "has" and not isinstance(value, str):
        raise ValueError(f"operand for 'has' must be a string: {where!r}")
    if op == "startswith" and not isinstance(value, str):
        raise ValueError(f"operand for 'startswith' must be a string: {where!r}")

# ---------------------------------------------------------------------------
# Abstract Database class
# ---------------------------------------------------------------------------

class Database:
    """
    Abstract interface for a Birddog-compatible database backend.

    Core concepts:
        - A BACKEND-specific record identifier (record_id: str).
        - A TABLE-specific business key field (TableSchema.key), used for lookups.
        - Table schemas described via Pydantic models (TableSchema, FieldSpec).

    Methods generally support both scalar and batch usage:
        - If you pass a scalar (str, dict), you get a scalar return value.
        - If you pass a list, you get a list of matching shape/order,
          except where documented otherwise (e.g., delete -> int count).

    All-or-none semantics:
        - For validation errors (MissingKey, InvalidFieldName, InvalidFieldValue),
          NO writes are attempted for any element of the batch.
        - For IO/backend errors (FailedIO), the final state may be partial or
          unknown; callers MUST assume some records may have been mutated.
    """

    def scan_all(self, table_name, where=None, fields=None, sort=None, view_name=None):
        """
        Convenience method to scan all records in a table using scan()
        """
        records, cursor = self.scan(table_name, where=where, fields=fields, sort=sort, view_name=view_name)
        while cursor:
            more, cursor = self.scan(table_name, cursor=cursor, where=where, fields=fields, sort=sort, view_name=view_name)
            records.extend(more)
        return records

    # ---------------------------------------------------------------------------
    # API Specification:
    #     scan()              - page through table records
    #     lookup()            - look up record ids based on unique keys
    #     read()              - return records given record ids
    #     write()             - create/update records
    #     delete()            - delete records
    #     create_links()      - link a source record to one or more targetss
    #     delete_links()      - delete one or more links from source to targets
    #     scan_links()        - page through record links
    #     get_links()         - return linked record ids from a given record
    #     set_attachments()   - attach one or more files to a record
    #     clear_attachments() - clear file attachments from a record
    # ---------------------------------------------------------------------------

    def scan(self, 
        table_name, 
        limit=100, 
        cursor=None, 
        where=None, 
        view_name=None, 
        sort=None, 
        fields=None, 
        raw=False):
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

            where:
                Optional filter for returned records: a (field_name, op, value)
                tuple, or an And/Or group of filters. See WHERE_OPS above.

            view_name:
                Optional name of view to scan. If specified, returned records 
                are limited to those included in the named view.

            fields:
                Optional list of fields to be included in the returned records.
                By default, all fields are included.

            sort:
                Optional sort specification. One sort key is a field name
                (ascending) or a (field_name, ascending) tuple. A list of keys
                sorts by each in turn. Ordering is only fully stable across
                pages when the last key is unique (e.g. Id).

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
        raise NotImplementedError

    def count(self, table_name, where=None, view_name=None):
        """
        Return the number of records in a table, optionally only those that
        match a filter (same form as scan()'s where) or are in a view.

        Implementations should get the count from the backend in a single
        request where they can; a backend without a native count may scan.

        Errors:
            - InvalidTableName
            - FailedIO
        """
        raise NotImplementedError

    def lookup(self, table_name, key_set):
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
        raise NotImplementedError

    def read(self, table_name, record_id, fields=None):
        """
        Read record(s) by record_id.

        Args:
            table_name:
                Table name.

            record_id:
                A single record_id (str) or a sequence of record_ids.

            fields:
                Optional list of fields to be included in the returned records.
                By default, all fields are included.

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
        raise NotImplementedError

    def write(self, table_name, records):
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
        raise NotImplementedError

    def update(self, table_name, records):
        """
        Update existing record(s) in a table using the table's key field. Never
        creates a record: use this for bookkeeping writes to records that are
        expected to exist, where write() would create a bare record if the key
        had been deleted in the meantime.

        Args:
            table_name:
                Logical table name. The table must have a key field.

            records:
                Either a single dict or a list/tuple of dicts, as for write().
                Partial update and validation semantics are the same as write().

        Returns:
            - If records is a single dict: the record_id of the updated record,
              or None if no record has that key.
            - If records is a batch: list of record_ids (or None) in input order.

        Semantics:
            - Keys with no record are skipped (logged), not created.
            - A record deleted between the key lookup and the update is
              skipped the same way.
            - On FailedIO, partial updates may have occurred.

        Errors:
            - InvalidTableName
            - SchemaError (table has no key field)
            - InvalidFieldName
            - InvalidFieldValue
            - FailedIO
        """
        raise NotImplementedError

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
            - On FailedIO, partial deletions may have occurred.

        Errors:
            - InvalidTableName
            - FailedIO
        """
        raise NotImplementedError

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
        raise NotImplementedError

    def set_links(self, table_name, link_field, links):
        """
        Replace the whole link set of many source records, in bulk.

        Args:
            table_name:
                Logical name of the source table that owns the relation field.

            link_field:
                Name of the relation field on the source table.

            links:
                {source record_id: list of target record_ids}.

        Semantics:
            - Each source record ends up linked to exactly its listed targets;
              links it had to anything else are REMOVED. Use create_links()
              to add to a record that may already have links.
            - Idempotent, so safe to retry.

        Errors:
            - InvalidTableName
            - InvalidFieldName
            - FailedIO
        """
        raise NotImplementedError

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
        raise NotImplementedError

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

        Errors:
            - InvalidTableName
            - InvalidFieldName
            - InvalidRecordId
            - FailedIO
        """
        raise NotImplementedError

    def get_links(self, table_name, link_field, source_record, target_ids=None):
        """
        Retrieve the linked target record_ids for a relation field on a source record.

        Args:
            table_name:
                Logical name of the source table that owns the relation field.

            link_field:
                Name of the relation field on the source table.

            source_record:
                Record_id ("Id") of the source record.

            target_ids:
                Optional collection of target record_ids. If given, only the subset
                of those targets that are currently linked is returned.

        Returns:
            A list of linked target record_ids (strings/ints as returned by NocoDB).
            If no links exist, returns an empty list.

        Semantics:
            - Supports both paged and non-paged NocoDB responses:
                * If NocoDB returns a paged payload with "list" and "pageInfo", the
                  method iterates pages until "isLastPage" is True.
                * If NocoDB returns a singular object with an "Id", that single Id is
                  returned as a one-element list.

        Errors:
            - InvalidTableName
            - InvalidFieldName
            - FailedIO
        """
        raise NotImplementedError

    def set_attachments(self, table_name, record_id, attachment_field, file_paths):
        """
        Replace the contents of an attachment field with one or more files.

        Semantics:
          - Uploads all provided files
          - Replaces the attachment field entirely
          - Does NOT preserve existing attachments
        """
        raise NotImplementedError

    def clear_attachments(self, table_name, record_id, attachment_field):
        """
        Clear (remove) all files from an attachment field.

        Semantics:
          - Replaces the attachment field with an empty list
          - Does NOT delete files from NocoDB storage
        """
        raise NotImplementedError
