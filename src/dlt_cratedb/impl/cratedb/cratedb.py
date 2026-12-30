# ruff: noqa: S608
import logging
from typing import Any, Dict, List, Optional, Sequence

from dlt.common.destination import DestinationCapabilitiesContext
from dlt.common.destination.client import (
    FollowupJobRequest,
    LoadJob,
    PreparedTableSchema,
)
from dlt.common.schema import Schema, TColumnHint
from dlt.common.storages import FileStorage
from dlt.destinations.exceptions import DatabaseUndefinedRelation, LoadJobTerminalException
from dlt.destinations.impl.postgres.postgres import PostgresClient
from dlt.destinations.insert_job_client import InsertValuesJobClient, InsertValuesLoadJob
from dlt.destinations.job_client_impl import SqlLoadJob
from dlt.destinations.sql_client import SqlClientBase
from dlt.destinations.sql_jobs import SqlMergeFollowupJob, SqlStagingReplaceFollowupJob
from dlt.destinations.utils import get_deterministic_temp_table_name

from dlt_cratedb.impl.cratedb.configuration import CrateDbClientConfiguration
from dlt_cratedb.impl.cratedb.sql_client import CrateDbSqlClient

# FIXME: The `UNIQUE` constraint is dearly missing.
#        When loading data multiple times, duplicates will happen.
HINT_TO_CRATEDB_ATTR: Dict[TColumnHint, str] = {"unique": ""}


logger = logging.getLogger(__name__)


class CrateDbStagingReplaceJob(SqlStagingReplaceFollowupJob):
    @classmethod
    def generate_sql(
        cls,
        table_chain: Sequence[PreparedTableSchema],
        sql_client: SqlClientBase[Any],
    ) -> List[str]:
        """
        CrateDB uses `ALTER CLUSTER SWAP TABLE`.

        -- https://github.com/crate/crate/issues/14833
        """
        sql: List[str] = []
        for table in table_chain:
            with sql_client.with_staging_dataset():
                staging_table_name = sql_client.make_qualified_table_name(table["name"])
            table_name = sql_client.make_qualified_table_name(table["name"])
            sql.extend(
                (
                    # Drop destination table.
                    f"DROP TABLE IF EXISTS {table_name};",
                    # Recreate destination table, because `ALTER CLUSTER SWAP TABLE` needs it.
                    (
                        f"CREATE TABLE IF NOT EXISTS {table_name} AS SELECT * FROM"
                        f" {staging_table_name} WHERE 1 = 0;"
                    ),
                    # Move the staging table to the destination schema.
                    f"ALTER CLUSTER SWAP TABLE {staging_table_name} TO {table_name};",
                    # CrateDB needs to flush writes.
                    f"REFRESH TABLE {table_name};",
                    # Recreate staging table not needed with CrateDB, because
                    # `ALTER CLUSTER SWAP TABLE` does not remove the source table.
                    (
                        f"CREATE TABLE IF NOT EXISTS {staging_table_name} AS SELECT * FROM"
                        f" {table_name} WHERE 1 = 0;"
                    ),
                    f"REFRESH TABLE {staging_table_name};",
                )
            )
        return sql


class CrateDbMergeJob(SqlMergeFollowupJob):
    """
    Run dlt's `delete-insert` and `scd2` merge SQL on CrateDB.

    Overrides only the statements CrateDB cannot run as dlt emits them:

    - Queries see a table as of its last refresh, whichever connection wrote it,
      so staging, destination and temp tables are refreshed before they are read.
    - CrateDB cannot resolve the correlated `EXISTS` subquery dlt uses to select
      the rows to delete, and has no tuple `IN`. Rows are selected with non-correlated
      subqueries instead, see `_gen_keys_in_staging`.
      -- https://github.com/crate/crate/issues/18107
    - CrateDB has no temporary tables. Nested chains use regular tables in the
      staging dataset instead, dropped at the end of the job.
    - CrateDB 6.2 rejects the untyped `(SELECT NULL)` dlt orders by when
      deduplicating without a `dedup_sort` column.
      -- https://github.com/crate/dlt-cratedb/issues/7

    -- https://github.com/crate/dlt-cratedb/issues/6
    """

    @classmethod
    def generate_sql(
        cls,
        table_chain: Sequence[PreparedTableSchema],
        sql_client: SqlClientBase[Any],
    ) -> List[str]:
        """
        Refresh the destination tables, so the merged data is queryable when the load returns.
        """
        sql = super().generate_sql(table_chain, sql_client)
        for table in table_chain:
            sql.append(f"REFRESH TABLE {sql_client.make_qualified_table_name(table['name'])};")
        return sql

    @classmethod
    def _gen_table_setup_clauses(
        cls,
        table_chain: Sequence[PreparedTableSchema],
        sql_client: SqlClientBase[Any],
    ) -> List[str]:
        """
        Refresh staging and destination tables, so the merge sees the rows the load jobs
        just wrote to staging, and destination rows written moments ago.
        """
        table_names: List[str] = []
        for table in table_chain:
            table_names.extend(sql_client.get_qualified_table_names(table["name"]))
        return [f"REFRESH TABLE {', '.join(table_names)};"]

    @classmethod
    def _gen_key_table_clauses(
        cls, primary_keys: Sequence[str], merge_keys: Sequence[str]
    ) -> List[str]:
        """
        One non-correlated condition per key set, instead of dlt's correlated `EXISTS`.

        The returned templates carry the `{d}` alias of the destination table, and the
        `{root}` and `{staging}` table names.
        """
        return [
            cls._gen_keys_in_staging(keys, "{d}", "{root}", "{staging}")
            for keys in (primary_keys, merge_keys)
            if keys
        ]

    @classmethod
    def _gen_keys_in_staging(
        cls, columns: Sequence[str], target: str, root: str, staging: str
    ) -> str:
        """
        A condition on `target`, a row of the `root` table, that holds when its key is in
        `staging`.

        A single key column is compared with `IN`, which CrateDB looks up in its index.
        CrateDB has no tuple `IN`, and evaluates an `IN` on an expression row by row, so a
        compound key would cost destination rows times staged rows. Instead, an equi-join
        selects the `root` rows whose key is staged, and `target` is compared by `_id`,
        which every CrateDB row carries. The join matches no NULL key part, as `=` does on
        PostgreSQL.
        """
        if len(columns) == 1:
            return f"{target}.{columns[0]} IN (SELECT s.{columns[0]} FROM {staging} AS s)"
        on = " AND ".join(f"r.{column} = s.{column}" for column in columns)
        return f"{target}._id IN (SELECT r._id FROM {root} AS r JOIN {staging} AS s ON {on})"

    @classmethod
    def gen_key_table_clauses(  # type: ignore[override]
        cls,
        root_table_name: str,
        staging_root_table_name: str,
        *keys: Sequence[str],
        for_delete: bool,
        source_filter: Optional[str] = None,
    ) -> List[str]:
        """
        dlt >= 1.18 passes `primary_keys, merge_keys`. Older releases pass the clauses
        rendered by `_gen_key_table_clauses`.

        A `source_filter` limits the staged rows that select destination rows, so a row
        the filter discards does not delete the destination row sharing its key.
        """
        key_clauses = cls._gen_key_table_clauses(*keys) if len(keys) == 2 else keys[0]
        staging = cls._gen_staging_source(staging_root_table_name, source_filter)
        condition = " OR ".join(
            clause.format(d="d", s="s", root=root_table_name, staging=staging)
            for clause in key_clauses
        )
        return [f"FROM {root_table_name} AS d WHERE {condition}"]

    @classmethod
    def _gen_staging_source(cls, staging_root_table_name: str, source_filter: Optional[str]) -> str:
        if not source_filter:
            return staging_root_table_name
        # a derived table applies the filter, so its bare columns resolve only to staging
        return f"(SELECT * FROM {staging_root_table_name} WHERE {source_filter})"

    @classmethod
    def _gen_keys_exist_in_staging_cond(
        cls,
        table_name: str,
        staging_root_table_name: str,
        key_columns: Sequence[str],
        sql_client: SqlClientBase[Any],
        source_filter: Optional[str] = None,
    ) -> str:
        """
        The condition of `_gen_keys_in_staging`, instead of dlt's correlated `EXISTS`.

        dlt >= 1.32 selects destination rows by a compound merge key with this condition.
        The destination table has no alias, so its qualified name prefixes its columns.

        dlt negates the condition to select absent rows, so it has to be two-valued. The
        compound form compares `_id`, which is never NULL, against a list of `_id` values,
        so it is. Wrapping it in `COALESCE` would also stop CrateDB looking `_id` up in its
        index, and cost destination rows times staged rows. A single-column `IN` is NULL
        where `EXISTS` is false, when the key is NULL, so `COALESCE` keeps it two-valued.
        """
        # what dlt's `gen_column_qualifier` returns, which dlt < 1.31 does not have
        qualifier = sql_client.make_qualified_table_name(table_name)
        staging = cls._gen_staging_source(staging_root_table_name, source_filter)
        present = cls._gen_keys_in_staging(key_columns, qualifier, qualifier, staging)
        if len(key_columns) > 1:
            return present
        return f"COALESCE({present}, FALSE)"

    @classmethod
    def gen_concat_sql(cls, columns: Sequence[str]) -> str:
        """
        Encode a compound key as one string, each part prefixed by its length.

        dlt < 1.32 selects the destination rows of an `scd2` compound merge key by this
        encoding. Merges with `delete-insert`, and `scd2` on later releases, use
        `_gen_keys_in_staging`.

        The length prefix keeps a value from forging a column boundary, so `('a:b', 'c')`
        and `('a', 'b:c')` stay distinct. `char_length(NULL)` and `|| NULL` are NULL, so a
        NULL key part never matches, the same result `=` gives on PostgreSQL. dlt's
        `CONCAT` reads NULL as an empty string.
        """
        return " || ".join(
            f"char_length({column}::TEXT)::TEXT || ':' || {column}::TEXT" for column in columns
        )

    @classmethod
    def default_order_by(cls) -> str:
        """
        CrateDB 6.2 cannot order by an untyped NULL.
        -- https://github.com/crate/dlt-cratedb/issues/7
        """
        return "(SELECT NULL::TEXT)"

    @classmethod
    def gen_merge_sql(
        cls,
        table_chain: Sequence[PreparedTableSchema],
        sql_client: SqlClientBase[Any],
    ) -> List[str]:
        """
        Drop the temp tables at the end. Only nested chains create them.
        """
        sql = super().gen_merge_sql(table_chain, sql_client)
        if len(table_chain) > 1:
            root_table_name = table_chain[0]["name"]
            for op in ("delete", "insert"):
                temp_table_name = cls._new_temp_table_name(root_table_name, op, sql_client)
                sql.append(f"DROP TABLE IF EXISTS {temp_table_name};")
        return sql

    @classmethod
    def _new_temp_table_name(cls, table_name: str, op: str, sql_client: SqlClientBase[Any]) -> str:
        """
        A regular table in the staging dataset, named deterministically, so a table left
        over by a failed load is dropped and recreated by the next one.
        """
        with sql_client.with_staging_dataset():
            return sql_client.make_qualified_table_name(
                cls._shorten_table_name(
                    get_deterministic_temp_table_name(table_name, op), sql_client
                )
            )

    @classmethod
    def _to_temp_table(  # type: ignore[override]
        cls,
        select_sql: str,
        temp_table_name: str,
        unique_column: str,
        sql_client: Optional[SqlClientBase[Any]] = None,
    ) -> str:
        """
        CrateDB has no temporary tables. Refresh the new table, so the statements
        consuming it see its rows.
        """
        return (
            f"DROP TABLE IF EXISTS {temp_table_name};\n"
            f"CREATE TABLE {temp_table_name} AS {select_sql};\n"
            f"REFRESH TABLE {temp_table_name};"
        )


def _fail_on_skipped_rows(file_path: str, table_name: str, stored: int, expected: int) -> None:
    """
    Raise a terminal error, because a retry would skip the same rows again.
    """
    if stored < expected:
        raise LoadJobTerminalException(
            file_path,
            f"CrateDB skipped {expected - stored} of {expected} rows for table {table_name}."
            " The other rows are stored. Common causes are text values longer than 32766"
            " bytes, JSON keys whose values have different types across rows, and JSON keys"
            " containing dots or square brackets.",
        )


class CrateDbInsertValuesLoadJob(InsertValuesLoadJob):
    """
    Fail the job when CrateDB skips rows.

    CrateDB does not raise an error when it cannot store some rows of a multi-row `INSERT`.
    It skips them, and only reports a lower row count.

    """

    def run(self) -> None:
        with FileStorage.open_zipsafe_ro(self._file_path, "r", encoding="utf-8") as f:
            expected = sum(1 for _ in f) - 2

        self._sql_client = self._job_client.sql_client
        table_name = self._sql_client.make_qualified_table_name(self.load_table_name)
        stored = 0
        for fragments in self._insert(table_name, self._file_path):
            with self._sql_client.execute_query("".join(fragments)) as cursor:
                stored += cursor.native_cursor.rowcount  # type: ignore[attr-defined]

        _fail_on_skipped_rows(self._file_path, table_name, stored, expected)


class CrateDbSqlLoadJob(SqlLoadJob):
    """
    Fail the job when CrateDB skips rows while copying them from staging.

    `merge` and `replace` copy with `INSERT INTO ... SELECT ...`, which skips rows like a
    multi-row `INSERT` does, for example when a JSON key has another type in the destination.
    """

    def run(self) -> None:
        self._sql_client = self._job_client.sql_client
        with FileStorage.open_zipsafe_ro(self._file_path, "r", encoding="utf-8") as f:
            statements = self._split_fragments(f.read())
        for statement in statements:
            # dlt writes each statement on one line, and starts the query with `SELECT`
            target, _, query = statement.partition(" SELECT ")
            if not (query and target.startswith("INSERT INTO ")):
                self._sql_client.execute_sql(statement)
                continue
            # count first, because the insert can change what its own query selects
            ((expected,),) = self._sql_client.execute_sql(
                f"SELECT count(*) FROM (SELECT {query}) AS batch"
            )
            with self._sql_client.execute_query(statement) as cursor:
                stored = cursor.native_cursor.rowcount  # type: ignore[attr-defined]
            table_name = target[len("INSERT INTO ") :].split("(")[0].strip()
            _fail_on_skipped_rows(self._file_path, table_name, stored, expected)


class CrateDbClient(PostgresClient):
    def __init__(
        self,
        schema: Schema,
        config: CrateDbClientConfiguration,
        capabilities: DestinationCapabilitiesContext,
    ) -> None:
        sql_client = CrateDbSqlClient(
            config.normalize_dataset_name(schema),
            config.normalize_staging_dataset_name(schema),
            config.credentials,
            capabilities,
        )
        InsertValuesJobClient.__init__(self, schema, config, sql_client)
        self.config: CrateDbClientConfiguration = config
        self.sql_client: CrateDbSqlClient = sql_client
        self.active_hints = HINT_TO_CRATEDB_ATTR if self.config.create_indexes else {}
        self.type_mapper = self.capabilities.get_type_mapper()

    def create_load_job(
        self,
        table: PreparedTableSchema,
        file_path: str,
        load_id: str,
        restore: bool = False,
    ) -> LoadJob:
        """
        CrateDB only supports the "insert values" paradigm.
        """
        job = InsertValuesJobClient.create_load_job(self, table, file_path, load_id, restore)
        if isinstance(job, InsertValuesLoadJob):
            return CrateDbInsertValuesLoadJob(file_path)
        if isinstance(job, SqlLoadJob):
            return CrateDbSqlLoadJob(file_path)
        return job

    def _create_merge_followup_jobs(
        self, table_chain: Sequence[PreparedTableSchema]
    ) -> List[FollowupJobRequest]:
        """
        Merge with `CrateDbMergeJob`, which runs dlt's `delete-insert` and `scd2` SQL.
        -- https://github.com/crate/dlt-cratedb/issues/6
        """
        return [CrateDbMergeJob.from_table_chain(table_chain, self.sql_client)]

    def complete_load(self, load_id: str) -> None:
        """
        Intercept to invoke `REFRESH TABLE ...` statements.

        dlt restores pipeline state by joining `_dlt_pipeline_state` to `_dlt_loads`, so
        both have to show this load's rows before the next run reads them back. The state
        row is written before the load is marked complete, so its table is refreshed first:
        a reader that sees this load in `_dlt_loads` also sees its state.
        """
        self._refresh_state_table()
        result = super().complete_load(load_id=load_id)
        table_name = self.sql_client.make_qualified_table_name(self.schema.loads_table_name)
        self.sql_client.execute_sql(f"REFRESH TABLE {table_name}")
        return result

    def _refresh_state_table(self) -> None:
        """
        Refresh the pipeline state table, when this schema syncs state.

        The schema can list the table while the destination lacks it, for example after it
        was dropped by hand: dlt skips DDL for a schema version it already stored. A load
        that writes no new state row succeeded in that case before, so keep it succeeding.
        """
        if self.schema.state_table_name not in self.schema.tables:
            return
        table_name = self.sql_client.make_qualified_table_name(self.schema.state_table_name)
        try:
            self.sql_client.execute_sql(f"REFRESH TABLE {table_name}")
        except DatabaseUndefinedRelation:
            logger.debug("State table %s absent; nothing to refresh.", table_name)

    def _commit_schema_update(self, schema: Schema, schema_str: str) -> None:
        """
        Intercept to invoke a `REFRESH TABLE ...` statement.
        """
        result = super()._commit_schema_update(schema=schema, schema_str=schema_str)
        table_name = self.sql_client.make_qualified_table_name(self.schema.version_table_name)
        self.sql_client.execute_sql(f"REFRESH TABLE {table_name}")
        return result

    def _delete_schema_in_storage(self, schema: Schema) -> None:
        """
        Intercept to invoke a `REFRESH TABLE ...` statement, and tolerate a missing
        version table. (#14)
        """
        try:
            result = super()._delete_schema_in_storage(schema=schema)
        except DatabaseUndefinedRelation:
            logger.debug(
                "Version table %s absent while deleting schema %s; nothing to delete.",
                self.schema.version_table_name,
                schema.name,
            )
            return None
        table_name = self.sql_client.make_qualified_table_name(self.schema.version_table_name)
        self.sql_client.execute_sql(f"REFRESH TABLE {table_name}")
        return result
