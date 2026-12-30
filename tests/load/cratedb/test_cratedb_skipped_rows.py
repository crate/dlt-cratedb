import uuid
from pathlib import Path
from typing import Any, Dict, Iterator, List

import dlt
import pytest
from dlt.pipeline.exceptions import PipelineStepFailed

import dlt_cratedb  # noqa: F401  -- registers `dlt.destinations.cratedb`
from dlt_cratedb.impl.cratedb.configuration import CrateDbCredentials
from dlt_cratedb.impl.cratedb.cratedb import CrateDbInsertValuesLoadJob

LONG_TEXT = "x" * 40_000


@pytest.fixture
def pipeline(credentials: CrateDbCredentials, tmp_path: Path) -> Iterator[dlt.Pipeline]:
    name = "test_skipped_" + uuid.uuid4().hex[:12]
    pipeline = dlt.pipeline(
        pipeline_name=name,
        pipelines_dir=str(tmp_path),
        destination=dlt.destinations.cratedb(credentials=credentials),
        dataset_name=name,
    )
    yield pipeline
    with pipeline.sql_client() as client:
        client.drop_dataset()
        with client.with_staging_dataset():
            client.drop_dataset()


def _load(pipeline: dlt.Pipeline, rows: List[Dict[str, Any]], **kwargs: Any) -> None:
    pipeline.run(rows, table_name="items", columns={"data": {"data_type": "json"}}, **kwargs)


def _stored_ids(pipeline: dlt.Pipeline) -> List[int]:
    with pipeline.sql_client() as client:
        table_name = client.make_qualified_table_name("items")
        client.execute_sql(f"REFRESH TABLE {table_name}")
        return [row[0] for row in client.execute_sql(f"SELECT id FROM {table_name} ORDER BY id")]


@pytest.mark.parametrize(
    "rows",
    [
        [{"id": 1, "body": "short"}, {"id": 2, "body": LONG_TEXT}],
        [{"id": 1, "data": {"k": 1}}, {"id": 2, "data": {"k": "abc"}}],
        [{"id": 1, "data": {"k": 1}}, {"id": 2, "data": {"a.b": 1}}],
    ],
    ids=["long-text", "json-type-conflict", "json-dotted-key"],
)
def test_skipped_row_fails_load(pipeline: dlt.Pipeline, rows: List[Dict[str, Any]]) -> None:
    with pytest.raises(PipelineStepFailed, match="CrateDB skipped 1 of 2 rows"):
        _load(pipeline, rows)
    assert len(_stored_ids(pipeline)) == 1


@pytest.fixture
def split_inserts(
    pipeline: dlt.Pipeline, credentials: CrateDbCredentials, monkeypatch: pytest.MonkeyPatch
) -> List[int]:
    """Load files with several small `INSERT` statements, and record how many each file took."""
    pipeline.destination = dlt.destinations.cratedb(credentials=credentials, max_query_length=2000)
    counts: List[int] = []
    insert = CrateDbInsertValuesLoadJob._insert

    def recorder(self: Any, table_name: str, file_path: str) -> Iterator[List[str]]:
        statements = list(insert(self, table_name, file_path))
        if self.load_table_name == "items":
            counts.append(len(statements))
        return iter(statements)

    monkeypatch.setattr(CrateDbInsertValuesLoadJob, "_insert", recorder)
    return counts


def test_skipped_row_in_split_file_fails_load(
    pipeline: dlt.Pipeline, split_inserts: List[int]
) -> None:
    """A file loaded with several `INSERT` statements is counted as a whole."""
    rows = [{"id": i, "body": "x" * 100} for i in range(100)]
    # the first statement holds several rows, so its long one is skipped without an error
    rows[1]["body"] = LONG_TEXT
    with pytest.raises(PipelineStepFailed, match="CrateDB skipped 1 of 100 rows"):
        _load(pipeline, rows)
    assert split_inserts[0] > 1


def test_split_file_without_skipped_rows(pipeline: dlt.Pipeline, split_inserts: List[int]) -> None:
    """Newlines, `%` and braces in values do not disturb the count or the statement."""
    _load(pipeline, [{"id": i, "body": "a\r\nb),\n(%s {} \x85"} for i in range(100)])
    assert split_inserts[0] > 1
    assert _stored_ids(pipeline) == list(range(100))


@pytest.mark.parametrize("strategy", ["delete-insert", "scd2"])
def test_skipped_row_in_copy_from_staging_fails_load(pipeline: dlt.Pipeline, strategy: str) -> None:
    """The staging table is new, so it stores the text that the destination's `k` cannot hold."""
    _load(pipeline, [{"id": 1, "data": {"k": 1}}])
    rows = [{"id": 2, "data": {"k": "abc"}}, {"id": 3, "data": {"other": 1}}]
    with pytest.raises(PipelineStepFailed, match="CrateDB skipped 1 of 2 rows"):
        _load(
            pipeline,
            rows,
            write_disposition={"disposition": "merge", "strategy": strategy},
            primary_key="id",
        )
    assert _stored_ids(pipeline) == [1, 3]
