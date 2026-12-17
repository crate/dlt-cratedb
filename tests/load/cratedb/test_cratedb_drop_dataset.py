"""Exercise dropping a dlt dataset against CrateDB's table-backed schemas."""

import uuid
from typing import Iterator, List

import pytest
from psycopg2 import sql

from dlt_cratedb.impl.cratedb.configuration import CrateDbCredentials
from dlt_cratedb.impl.cratedb.factory import cratedb
from dlt_cratedb.impl.cratedb.sql_client import CrateDbSqlClient


@pytest.fixture
def dataset_clients(credentials: CrateDbCredentials) -> Iterator[List[CrateDbSqlClient]]:
    prefix = f"test_drop_{uuid.uuid4().hex[:12]}"
    caps = cratedb().capabilities()
    clients = [
        CrateDbSqlClient(name, f"{name}_staging", credentials, caps)
        for name in (prefix, f"{prefix}_other")
    ]
    try:
        yield clients
    finally:
        # Do not use drop_dataset for cleanup: this must work against the old code too.
        for client in clients:
            with client:
                for table in _table_names(client):
                    with client.native_connection.cursor() as cursor:
                        cursor.execute(
                            sql.SQL("DROP TABLE IF EXISTS {}").format(
                                sql.Identifier(client.dataset_name, table)
                            )
                        )


def _table_names(client: CrateDbSqlClient) -> List[str]:
    return [
        name
        for (name,) in client.execute_sql(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = %s AND table_type = 'BASE TABLE' ORDER BY table_name",
            client.dataset_name,
        )
    ]


def _create_table(client: CrateDbSqlClient, name: str) -> None:
    with client.native_connection.cursor() as cursor:
        cursor.execute(
            sql.SQL("CREATE TABLE {} (id INT) CLUSTERED INTO 1 SHARDS").format(
                sql.Identifier(client.dataset_name, name)
            )
        )


def test_drop_dataset_removes_only_target_tables(
    dataset_clients: List[CrateDbSqlClient],
) -> None:
    target, other = dataset_clients
    with other:
        _create_table(other, "items")
    with target:
        target.create_dataset()
        _create_table(target, "items")
        _create_table(target, "MixedCase")
        assert _table_names(target) == ["MixedCase", "_placeholder", "items"]

        target.drop_dataset()
        assert _table_names(target) == []

        # A second call sees no tables and must keep succeeding.
        target.drop_dataset()

    with other:
        assert _table_names(other) == ["items"]


def test_drop_dataset_without_placeholder(dataset_clients: List[CrateDbSqlClient]) -> None:
    target, _ = dataset_clients
    with target:
        _create_table(target, "items")
        target.drop_dataset()
        assert _table_names(target) == []
