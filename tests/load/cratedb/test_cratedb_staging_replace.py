"""Regression coverage for insert-from-staging replacement (GH-76)."""

import uuid

import dlt

import dlt_cratedb  # noqa: F401  -- registers `dlt.destinations.cratedb`
from dlt_cratedb.impl.cratedb.configuration import CrateDbCredentials


def test_insert_from_staging_reads_current_load(credentials: CrateDbCredentials) -> None:
    """Read the current batch from every table in the replacement chain."""
    dataset = "test_replace_" + uuid.uuid4().hex[:12]
    pipeline = dlt.pipeline(
        pipeline_name=dataset,
        dataset_name=dataset,
        destination=dlt.destinations.cratedb(
            credentials=credentials, replace_strategy="insert-from-staging"
        ),
    )

    def replace(value: int) -> None:
        info = pipeline.run(
            [{"value": value, "children": [{"value": value * 10}]}],
            table_name="items",
            write_disposition="replace",
        )
        assert not info.has_failed_jobs, info

    try:
        replace(0)  # Bootstrap the main and staging table schemas.
        with pipeline.sql_client() as client:
            for schema in (dataset, dataset + "_staging"):
                for name in ("items", "items__children"):
                    table = f'"{schema}"."{name}"'
                    client.execute_sql(f"ALTER TABLE {table} SET (refresh_interval = 0)")
                    client.execute_sql(f"REFRESH TABLE {table}")

        for value in (1, 2, 3):
            replace(value)
            with pipeline.sql_client() as client:
                for name, expected in (("items", value), ("items__children", value * 10)):
                    table = client.make_qualified_table_name(name)
                    assert client.execute_sql(f"SELECT value FROM {table}") == [(expected,)]
    finally:
        with pipeline.sql_client() as client:
            tables = client.execute_sql(
                "SELECT table_schema, table_name FROM information_schema.tables"
                " WHERE table_schema IN (%s, %s) AND table_type = 'BASE TABLE'",
                dataset,
                dataset + "_staging",
            )
            for schema, name in tables:
                client.execute_sql(f'DROP TABLE IF EXISTS "{schema}"."{name}"')
