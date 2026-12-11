"""Tests for promote_parquet_load and rollback_parquet_load.

BigQuery and Cloud Storage are mocked; the Parquet files are real, written
with pyarrow to a temp folder, so footer row counts are read for real.
"""

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from google.api_core.exceptions import BadRequest, NotFound
from google.cloud import bigquery

from gbq_connector import PromotionError, promote_parquet_load, rollback_parquet_load

BUCKET = "bucket"
PROD = "proj.prod.events"
LOAD_ID = "20261205T1100"
NEW_URI = f"gs://{BUCKET}/events/load_id={LOAD_ID}/*.parquet"
OLD_URI = "gs://bucket/events/load_id=20261204T1100/*.parquet"
SCHEMA = [bigquery.SchemaField("id", "INTEGER")]


def _blob(path, name):
    blob = MagicMock()
    blob.name = name
    blob.bucket.name = BUCKET
    blob.size = path.stat().st_size if path else 0
    blob.open.side_effect = lambda mode: open(path, mode)
    return blob


@pytest.fixture
def gcs(tmp_path):
    """A GCS client listing two Parquet files (3 + 2 rows) and a _SUCCESS marker."""
    blobs = []
    for i, rows in enumerate([3, 2]):
        path = tmp_path / f"part-{i}.parquet"
        pq.write_table(pa.table({"id": list(range(rows))}), path)
        blobs.append(_blob(path, f"events/load_id={LOAD_ID}/part-{i}.parquet"))
    blobs.append(_blob(None, f"events/load_id={LOAD_ID}/_SUCCESS"))
    client = MagicMock()
    client.list_blobs.return_value = blobs
    return client


def make_bq(new_rows=5, old_rows=4, prod="external"):
    """A BigQuery client whose queries return the given counts.

    prod: "external" (existing external table), "missing", or "native".
    old_rows: an int, or an exception to raise when prod is counted.
    """
    bq = MagicMock()

    def query(sql, job_config=None):
        job = MagicMock()
        if "LIMIT 0" in sql:
            job.result.return_value.schema = SCHEMA
        elif "FROM candidate" in sql:
            job.result.return_value = [SimpleNamespace(n=new_rows)]
        elif PROD in sql:
            if isinstance(old_rows, Exception):
                raise old_rows
            job.result.return_value = [SimpleNamespace(n=old_rows)]
        else:
            raise AssertionError(f"unexpected query: {sql}")
        return job

    bq.query.side_effect = query

    if prod == "missing":
        bq.get_table.side_effect = NotFound("no table")
    else:
        table = MagicMock()
        if prod == "native":
            table.external_data_configuration = None
        else:
            table.external_data_configuration.source_uris = [OLD_URI]
        bq.get_table.return_value = table
    return bq


def promote(bq, gcs, **kwargs):
    return promote_parquet_load(
        LOAD_ID, BUCKET, "events/", PROD, bq_client=bq, gcs_client=gcs, **kwargs
    )


# ---- promote_parquet_load -------------------------------------------------

@pytest.mark.parametrize("load_id", ["2026-12-05", "x; DROP TABLE y", "a/b", ""])
def test_rejects_unsafe_load_id(load_id, gcs):
    with pytest.raises(ValueError):
        promote_parquet_load(load_id, BUCKET, "events", PROD,
                             bq_client=make_bq(), gcs_client=gcs)


def test_no_parquet_files(gcs):
    gcs.list_blobs.return_value = [b for b in gcs.list_blobs.return_value
                                   if b.name.endswith("_SUCCESS")]
    with pytest.raises(PromotionError, match="No .parquet files"):
        promote(make_bq(), gcs)


def test_footer_count_mismatch_publishes_nothing(gcs):
    bq = make_bq(new_rows=4)
    with pytest.raises(PromotionError, match="does not match"):
        promote(bq, gcs)
    bq.update_table.assert_not_called()
    bq.create_table.assert_not_called()


def test_first_load_creates_table(gcs):
    bq = make_bq(prod="missing")
    assert promote(bq, gcs) == []
    table = bq.create_table.call_args.args[0]
    assert table.external_data_configuration.source_uris == [NEW_URI]
    assert list(table.schema) == SCHEMA
    bq.update_table.assert_not_called()


def test_promotes_existing_table_in_place(gcs):
    bq = make_bq(new_rows=5, old_rows=4)
    assert promote(bq, gcs) == [OLD_URI]

    # Only the .parquet files are listed under the load's prefix
    gcs.list_blobs.assert_called_once_with(BUCKET, prefix=f"events/load_id={LOAD_ID}/")
    prod, fields = bq.update_table.call_args.args
    assert fields == ["external_data_configuration", "schema"]
    assert prod.external_data_configuration.source_uris == [NEW_URI]
    assert prod.schema == SCHEMA
    bq.create_table.assert_not_called()


def test_uses_schema_file_when_given(gcs):
    bq = make_bq()
    file_schema = [bigquery.SchemaField("id", "STRING")]
    bq.schema_from_json.return_value = file_schema
    promote(bq, gcs, schema_path="schema.json")
    bq.schema_from_json.assert_called_once_with("schema.json")
    assert bq.update_table.call_args.args[0].schema == file_schema
    assert not any("LIMIT 0" in c.args[0] for c in bq.query.call_args_list)


@pytest.mark.parametrize("old_rows", [10, 2])
def test_size_check_failure_publishes_nothing(old_rows, gcs):
    bq = make_bq(new_rows=5, old_rows=old_rows)
    with pytest.raises(PromotionError, match="failed size check"):
        promote(bq, gcs)
    bq.update_table.assert_not_called()


def test_empty_prod_skips_size_check(gcs, caplog):
    bq = make_bq(old_rows=0)
    with caplog.at_level(logging.WARNING):
        assert promote(bq, gcs) == [OLD_URI]
    assert "size check was skipped" in caplog.text
    bq.update_table.assert_called_once()


def test_prod_count_failure_publishes_nothing(gcs):
    bq = make_bq(old_rows=BadRequest("files missing"))
    with pytest.raises(PromotionError, match="Could not count rows"):
        promote(bq, gcs)
    bq.update_table.assert_not_called()


def test_prod_not_external(gcs):
    bq = make_bq(prod="native")
    with pytest.raises(PromotionError, match="not an external table"):
        promote(bq, gcs)
    bq.update_table.assert_not_called()


# ---- rollback_parquet_load ------------------------------------------------

def test_rollback_requires_previous_uris():
    with pytest.raises(ValueError, match="nothing to roll back"):
        rollback_parquet_load(PROD, [], bq_client=make_bq())


def test_rollback_repoints_prod():
    bq = make_bq()
    bq.get_table.return_value.external_data_configuration.source_uris = [NEW_URI]

    assert rollback_parquet_load(PROD, [OLD_URI], bq_client=bq) == [NEW_URI]

    prod, fields = bq.update_table.call_args.args
    assert fields == ["external_data_configuration", "schema"]
    assert prod.external_data_configuration.source_uris == [OLD_URI]
    assert prod.schema == SCHEMA


def test_rollback_rejects_native_table():
    with pytest.raises(ValueError, match="not an external table"):
        rollback_parquet_load(PROD, [OLD_URI], bq_client=make_bq(prod="native"))
