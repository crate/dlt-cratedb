import uuid
from pathlib import Path
from typing import Any, List, Optional, Sequence, Tuple

import dlt
import pytest

import dlt_cratedb  # noqa: F401  -- registers `dlt.destinations.cratedb`
from dlt_cratedb.impl.cratedb.configuration import CrateDbCredentials
from dlt_cratedb.impl.cratedb.sql_client import CrateDbSqlClient

TABLES_QUERY = (
    "SELECT table_name, table_type FROM information_schema.tables WHERE table_schema = %s"
)


def _recording_client(
    rows: Optional[Sequence[Sequence[Any]]],
) -> Tuple[CrateDbSqlClient, List[Any]]:
    """A CrateDB SQL client that records its statements instead of connecting to CrateDB."""
    client = CrateDbSqlClient(
        "drops",
        "drops_staging",
        CrateDbCredentials("cratedb://crate:@localhost:5432/"),
        dlt.destinations.cratedb().capabilities(),
    )
    issued: List[Any] = []

    def execute_sql(sql: str, *args: Any, **kwargs: Any) -> Any:
        issued.append((sql, args))
        return rows if sql.startswith("SELECT") else None

    client.execute_sql = execute_sql  # type: ignore[method-assign]
    return client, issued


def test_drop_dataset_drops_every_relation_of_the_dataset() -> None:
    client, issued = _recording_client(
        [
            ("_dlt_loads", "BASE TABLE"),
            ("_placeholder", "BASE TABLE"),
            ("t", "BASE TABLE"),
            ("t_view", "VIEW"),
            ('Mixed"Case', "BASE TABLE"),
            ("f", "FOREIGN"),
        ]
    )

    client.drop_dataset()

    assert issued == [
        (TABLES_QUERY, ("drops",)),
        ('DROP VIEW IF EXISTS "drops"."t_view"', ()),
        ('DROP TABLE IF EXISTS "drops"."_dlt_loads"', ()),
        ('DROP TABLE IF EXISTS "drops"."_placeholder"', ()),
        ('DROP TABLE IF EXISTS "drops"."t"', ()),
        ('DROP TABLE IF EXISTS "drops"."Mixed""Case"', ()),
        ('DROP FOREIGN TABLE IF EXISTS "drops"."f"', ()),
    ]


@pytest.mark.parametrize("rows", [[], None])
def test_drop_dataset_without_tables(rows: Optional[Sequence[Sequence[Any]]]) -> None:
    client, issued = _recording_client(rows)

    client.drop_dataset()

    assert issued == [(TABLES_QUERY, ("drops",))]


def _table_names(pipeline: dlt.Pipeline) -> List[str]:
    with pipeline.sql_client() as client:
        rows = client.execute_sql(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = %s",
            pipeline.dataset_name,
        )
    return sorted(row[0] for row in rows or [])


def test_drop_dataset_drops_all_tables(credentials: CrateDbCredentials, tmp_path: Path) -> None:
    dataset_name = "test_drop_dataset_" + uuid.uuid4().hex[:12]
    pipeline = dlt.pipeline(
        pipeline_name=dataset_name,
        pipelines_dir=str(tmp_path),
        destination=dlt.destinations.cratedb(credentials=credentials),
        dataset_name=dataset_name,
        dev_mode=False,
    )
    pipeline.run([{"id": 1}], table_name="t")
    assert "t" in _table_names(pipeline)
    assert "_placeholder" in _table_names(pipeline)

    with pipeline.sql_client() as client:
        dataset = client.fully_qualified_dataset_name()
        server = f"{dataset_name}_server"
        client.execute_sql(f"CREATE VIEW {dataset}.v AS SELECT * FROM {dataset}.t")
        client.execute_sql(
            f"CREATE SERVER {server} FOREIGN DATA WRAPPER jdbc"
            " OPTIONS (url 'jdbc:postgresql://localhost:5432/')"
        )
        try:
            client.execute_sql(f"CREATE FOREIGN TABLE {dataset}.f (id INT) SERVER {server}")
            client.drop_dataset()
        finally:
            client.execute_sql(f"DROP SERVER {server} CASCADE")

    assert _table_names(pipeline) == []
