"""Tests for promote_parquet_partition.

BigQuery and Cloud Storage are mocked; the Parquet files are real, written
with pyarrow to a temp folder, so footer row counts are read for real. The
fake BigQuery client keeps real bigquery.Table objects by table_id.
"""

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from google.api_core.exceptions import BadRequest, Conflict, NotFound
from google.cloud import bigquery
from google.cloud.bigquery import SchemaField

from gbq_connector import PromotionError, promote_parquet_partition
from gbq_connector.workflows.promote_partition import _sql_type

BUCKET = "bucket"
PROD = "proj.overgrad.students"
ROOT = "overgrad/students/grad_year=2027"
LOAD_ID = "20261205T110000"
OLD_LOAD = "20261204T110000"
FILES = [f"gs://{BUCKET}/{ROOT}/load_id={LOAD_ID}/part-{i}.parquet" for i in range(2)]
STAGED = [SchemaField("id", "INTEGER"), SchemaField("name", "STRING")]
PUBLISHED = [*STAGED, SchemaField("grad_year", "INTEGER"), SchemaField("load_id", "STRING")]


def _blob(path, name):
    blob = MagicMock()
    blob.name = name
    blob.bucket.name = BUCKET
    blob.size = path.stat().st_size if path else 0
    blob.open.side_effect = lambda mode: open(path, mode)
    return blob


@pytest.fixture
def gcs(tmp_path):
    """Two Parquet files (3 + 2 rows), an empty .parquet file and a _SUCCESS marker."""
    blobs = []
    for i, rows in enumerate([3, 2]):
        path = tmp_path / f"part-{i}.parquet"
        pq.write_table(pa.table({"id": list(range(rows))}), path)
        blobs.append(_blob(path, f"{ROOT}/load_id={LOAD_ID}/part-{i}.parquet"))
    blobs.append(_blob(None, f"{ROOT}/load_id={LOAD_ID}/part-9.parquet"))
    blobs.append(_blob(None, f"{ROOT}/load_id={LOAD_ID}/_SUCCESS"))
    client = MagicMock()
    client.list_blobs.return_value = blobs
    return client


def partitioned_table(schema=PUBLISHED, field="grad_year", interval=1):
    table = bigquery.Table(PROD, schema=schema)
    table.range_partitioning = bigquery.RangePartitioning(
        field=field, range_=bigquery.PartitionRange(start=2000, end=2100, interval=interval))
    return table


def make_bq(target="partitioned", new_rows=5, old_rows=4, old_ids=(OLD_LOAD,),
            staged_schema=STAGED, load_error=None, publish_error=None):
    """A BigQuery client holding the target table and the staging table.

    target: "partitioned", "unpartitioned", "missing", or a bigquery.Table.
    The publish query is recorded in bq.published as (sql, job_config).
    """
    bq = MagicMock()
    bq.project = "proj"
    bq.tables = {}
    bq.dropped = []
    bq.published = []
    if target == "partitioned":
        target = partitioned_table()
    elif target == "unpartitioned":
        target = bigquery.Table(PROD, schema=[*STAGED, SchemaField("load_id", "STRING")])
    if target != "missing":
        bq.tables[target.table_id] = target

    def get_table(ref):
        table_id = ref.table_id if hasattr(ref, "table_id") else ref.split(".")[-1]
        if table_id not in bq.tables:
            raise NotFound(table_id)
        return bq.tables[table_id]

    def create_table(table, exists_ok=False):
        if table.table_id in bq.tables:
            if not exists_ok:
                raise Conflict(table.table_id)
            return bq.tables[table.table_id]
        bq.tables[table.table_id] = table
        return table

    def load_table_from_uri(uris, ref, job_config=None):
        bq.loaded = (list(uris), job_config)
        job = MagicMock()
        if load_error:
            job.result.side_effect = load_error
        else:
            stage = bq.tables[ref.table_id]
            stage.schema = staged_schema
            stage._properties["numRows"] = str(new_rows)
        return job

    def query(sql, job_config=None):
        job = MagicMock()
        if sql.startswith("SELECT COUNT(*)"):
            job.result.return_value = [SimpleNamespace(n=old_rows, ids=list(old_ids))]
        else:
            if publish_error:
                raise publish_error
            bq.published.append((sql, job_config))
        return job

    def delete_table(ref, not_found_ok=False):
        bq.dropped.append(ref.table_id)
        bq.tables.pop(ref.table_id, None)

    bq.get_table.side_effect = get_table
    bq.create_table.side_effect = create_table
    bq.load_table_from_uri.side_effect = load_table_from_uri
    bq.query.side_effect = query
    bq.delete_table.side_effect = delete_table
    return bq


def promote(bq, gcs, partition_value=2027, **kwargs):
    return promote_parquet_partition(LOAD_ID, BUCKET, ROOT + "/", PROD, partition_value,
                                     bq_client=bq, gcs_client=gcs, **kwargs)


def staging_tables(bq):
    return [c.args[0] for c in bq.create_table.call_args_list
            if c.args[0].table_id.startswith("_stage_")]


def assert_staging_dropped(bq):
    stages = staging_tables(bq)
    assert len(stages) == 1
    assert bq.dropped == [stages[0].table_id]
    assert not any(t.startswith("_stage_") for t in bq.tables)


def params(config):
    return {p.name: p.value for p in config.query_parameters}


# ---- argument checks ----------------------------------------------------------

@pytest.mark.parametrize("load_id", ["2026-12-05", "x; DROP TABLE y", "a/b", ""])
def test_rejects_unsafe_load_id(load_id, gcs):
    with pytest.raises(ValueError, match="load_id"):
        promote_parquet_partition(load_id, BUCKET, ROOT, PROD, 2027,
                                  bq_client=make_bq(), gcs_client=gcs)


@pytest.mark.parametrize("value", ["2027", 2027.0, True, 1999, 2100])
def test_rejects_bad_partition_value(value, gcs):
    with pytest.raises(ValueError, match="partition_value"):
        promote(make_bq(), gcs, partition_value=value)


def test_no_parquet_files(gcs):
    gcs.list_blobs.return_value = [b for b in gcs.list_blobs.return_value
                                   if b.name.endswith("_SUCCESS")]
    bq = make_bq()
    with pytest.raises(PromotionError, match="No .parquet files"):
        promote(bq, gcs)
    bq.create_table.assert_not_called()


# ---- staging and validation -----------------------------------------------------

def test_loads_exactly_the_counted_files(gcs):
    bq = make_bq()
    promote(bq, gcs)
    gcs.list_blobs.assert_called_once_with(BUCKET, prefix=f"{ROOT}/load_id={LOAD_ID}/")
    uris, config = bq.loaded
    # Not the empty part file nor _SUCCESS, so the footer count covers the same files
    assert uris == FILES
    assert config.source_format == bigquery.SourceFormat.PARQUET
    assert config.write_disposition == bigquery.WriteDisposition.WRITE_TRUNCATE
    assert config.parquet_options.enable_list_inference is True


def test_staging_table_expires_and_is_named_for_the_load(gcs):
    bq = make_bq()
    promote(bq, gcs)
    stage = staging_tables(bq)[0]
    assert stage.dataset_id == "overgrad"
    assert stage.table_id.startswith(f"_stage_students_2027_{LOAD_ID}_")
    assert stage.expires is not None
    assert_staging_dropped(bq)


def test_staging_dataset_can_be_set(gcs):
    bq = make_bq()
    promote(bq, gcs, staging_dataset="other.scratch")
    stage = staging_tables(bq)[0]
    assert (stage.project, stage.dataset_id) == ("other", "scratch")


def test_footer_count_mismatch_publishes_nothing(gcs):
    bq = make_bq(new_rows=4)
    with pytest.raises(PromotionError, match="does not match"):
        promote(bq, gcs)
    assert bq.published == []
    assert_staging_dropped(bq)


def test_load_job_failure_publishes_nothing(gcs):
    bq = make_bq(load_error=BadRequest("bad parquet"))
    with pytest.raises(PromotionError, match="Could not load"):
        promote(bq, gcs)
    assert bq.published == []
    assert_staging_dropped(bq)


@pytest.mark.parametrize("column", ["grad_year", "load_id", "Load_ID"])
def test_rejects_files_with_columns_it_writes(column, gcs):
    bq = make_bq(staged_schema=[*STAGED, SchemaField(column, "INTEGER")])
    with pytest.raises(PromotionError, match="Remove them"):
        promote(bq, gcs)
    assert bq.published == []
    assert_staging_dropped(bq)


# ---- size check ---------------------------------------------------------------

@pytest.mark.parametrize("old_rows", [10, 2])
def test_size_check_failure_publishes_nothing(old_rows, gcs):
    bq = make_bq(new_rows=5, old_rows=old_rows)
    with pytest.raises(PromotionError, match="failed size check"):
        promote(bq, gcs)
    assert bq.published == []
    assert_staging_dropped(bq)


def test_size_check_counts_only_the_partition(gcs):
    bq = make_bq()
    promote(bq, gcs)
    count_sql, = [c.args[0] for c in bq.query.call_args_list
                  if c.args[0].startswith("SELECT COUNT(*)")]
    assert f"FROM `{PROD}` WHERE `grad_year` = @partition_value" in count_sql
    config = bq.query.call_args_list[0].kwargs["job_config"]
    assert params(config) == {"partition_value": 2027}


def test_relaxed_ratio_allows_rollback(gcs):
    bq = make_bq(new_rows=5, old_rows=100)
    assert promote(bq, gcs, min_ratio=0, max_ratio=float("inf")) == OLD_LOAD
    assert len(bq.published) == 1


def test_empty_partition_skips_size_check(gcs, caplog):
    bq = make_bq(old_rows=0, old_ids=())
    with caplog.at_level(logging.WARNING):
        assert promote(bq, gcs) is None
    assert "size check was skipped" in caplog.text
    assert len(bq.published) == 1


def test_count_failure_publishes_nothing(gcs):
    bq = make_bq()
    bq.query.side_effect = BadRequest("boom")
    with pytest.raises(PromotionError, match="Could not count"):
        promote(bq, gcs)
    assert_staging_dropped(bq)


# ---- publishing a partition ----------------------------------------------------

def test_replaces_only_its_partition(gcs):
    bq = make_bq()
    assert promote(bq, gcs) == OLD_LOAD

    (sql, config), = bq.published
    assert config.destination.table_id == "students$2027"
    assert config.destination.dataset_id == "overgrad"
    assert config.write_disposition == bigquery.WriteDisposition.WRITE_TRUNCATE
    assert bigquery.SchemaUpdateOption.ALLOW_FIELD_ADDITION in config.schema_update_options
    assert params(config) == {"load_id": LOAD_ID, "partition_value": 2027}
    # Columns in the table's order; the function writes grad_year and load_id
    assert sql.startswith(
        "SELECT `id`, `name`, @partition_value AS `grad_year`, @load_id AS `load_id` FROM "
        "`proj.overgrad._stage_students_2027_")
    # The existing table is written to, never recreated or dropped
    assert staging_tables(bq) == [c.args[0] for c in bq.create_table.call_args_list]
    assert "students" not in bq.dropped
    assert_staging_dropped(bq)


def test_new_columns_are_added_and_missing_ones_are_null(gcs, caplog):
    staged = [SchemaField("id", "INTEGER"), SchemaField("email", "STRING")]
    table = partitioned_table(schema=[
        SchemaField("id", "INTEGER"),
        SchemaField("grad_year", "INTEGER"),
        SchemaField("load_id", "STRING"),
        SchemaField("name", "STRING"),
        SchemaField("tags", "STRING", mode="REPEATED"),
    ])
    bq = make_bq(target=table, staged_schema=staged)
    with caplog.at_level(logging.WARNING):
        promote(bq, gcs)
    (sql, _), = bq.published
    assert sql.startswith(
        "SELECT `id`, @partition_value AS `grad_year`, @load_id AS `load_id`, "
        "CAST(NULL AS STRING) AS `name`, CAST(NULL AS ARRAY<STRING>) AS `tags`, "
        "`email` FROM ")
    assert "['name', 'tags']" in caplog.text


def test_previous_is_newest_when_partition_holds_several_loads(gcs, caplog):
    bq = make_bq(old_ids=("20261201T110000", OLD_LOAD))
    with caplog.at_level(logging.WARNING):
        assert promote(bq, gcs) == OLD_LOAD
    assert "several loads" in caplog.text


def test_first_load_creates_range_partitioned_table(gcs):
    bq = make_bq(target="missing", staged_schema=[
        SchemaField("id", "INTEGER", mode="REQUIRED"), SchemaField("name", "STRING")])
    assert promote(bq, gcs, partition_range=(2010, 2040)) is None

    created = [c for c in bq.create_table.call_args_list
               if c.args[0].table_id == "students"]
    assert len(created) == 1
    table = created[0].args[0]
    # exists_ok: a run for another grad year may create it at the same moment
    assert created[0].kwargs == {"exists_ok": True}
    rp = table.range_partitioning
    assert (rp.field, rp.range_.start, rp.range_.end, rp.range_.interval) == (
        "grad_year", 2010, 2040, 1)
    assert [(f.name, f.field_type, f.mode) for f in table.schema] == [
        ("id", "INTEGER", "NULLABLE"),
        ("name", "STRING", "NULLABLE"),
        ("grad_year", "INT64", "NULLABLE"),
        ("load_id", "STRING", "NULLABLE"),
    ]
    # No size check on the first load
    assert not any(c.args[0].startswith("SELECT COUNT(*)") for c in bq.query.call_args_list)
    (_, config), = bq.published
    assert config.destination.table_id == "students$2027"
    assert_staging_dropped(bq)


def test_first_load_race_uses_table_another_run_created(gcs):
    # Another grad year's run creates the table after this one found it missing
    bq = make_bq(target="missing")
    real_load = bq.load_table_from_uri.side_effect

    def load_then_other_run_creates(uris, ref, job_config=None):
        bq.tables["students"] = partitioned_table(
            schema=[*PUBLISHED, SchemaField("email", "STRING")])
        return real_load(uris, ref, job_config)

    bq.load_table_from_uri.side_effect = load_then_other_run_creates
    promote(bq, gcs)
    (sql, _), = bq.published
    # Written against the other run's table, including the column it added
    assert "CAST(NULL AS STRING) AS `email`" in sql


def test_first_load_race_with_wrong_layout_publishes_nothing(gcs):
    bq = make_bq(target="missing")
    real_load = bq.load_table_from_uri.side_effect

    def load_then_other_run_creates(uris, ref, job_config=None):
        bq.tables["students"] = partitioned_table(field="cohort")
        return real_load(uris, ref, job_config)

    bq.load_table_from_uri.side_effect = load_then_other_run_creates
    with pytest.raises(PromotionError, match="not integer-range partitioned"):
        promote(bq, gcs)
    assert bq.published == []
    assert_staging_dropped(bq)


def test_publish_failure_raises_promotion_error(gcs):
    bq = make_bq(publish_error=BadRequest("Field id has changed type"))
    with pytest.raises(PromotionError, match="Could not write load"):
        promote(bq, gcs)
    assert_staging_dropped(bq)


@pytest.mark.parametrize("table, match", [
    (partitioned_table(field="cohort"), "not integer-range partitioned on 'grad_year'"),
    (partitioned_table(interval=5), "interval 5"),
    (bigquery.Table(PROD, schema=PUBLISHED), "not integer-range partitioned"),
])
def test_refuses_table_with_wrong_layout(table, match, gcs):
    bq = make_bq(target=table)
    with pytest.raises(PromotionError, match=match):
        promote(bq, gcs)
    # Checked before anything is staged
    bq.create_table.assert_not_called()


def test_refuses_value_outside_existing_table_range(gcs):
    bq = make_bq()
    with pytest.raises(PromotionError, match="outside the table's partition range"):
        promote(bq, gcs, partition_value=2150, partition_range=(2000, 2200))
    bq.create_table.assert_not_called()


def test_refuses_view(gcs):
    view = partitioned_table()
    view._properties["type"] = "VIEW"
    with pytest.raises(PromotionError, match="not a native table"):
        promote(make_bq(target=view), gcs)


# ---- unpartitioned mode -------------------------------------------------------

def test_unpartitioned_replaces_whole_table(gcs):
    bq = make_bq(target="unpartitioned")
    assert promote(bq, gcs, partition_value=None) == OLD_LOAD

    count_sql = bq.query.call_args_list[0].args[0]
    assert count_sql.startswith("SELECT COUNT(*)")
    assert "WHERE" not in count_sql
    (sql, config), = bq.published
    assert sql.startswith("SELECT *, @load_id AS `load_id` FROM `proj.overgrad._stage_students_all_")
    assert config.destination.table_id == "students"
    assert config.write_disposition == bigquery.WriteDisposition.WRITE_TRUNCATE
    assert not config.schema_update_options
    assert params(config) == {"load_id": LOAD_ID}
    assert_staging_dropped(bq)


def test_unpartitioned_first_load_lets_query_create_table(gcs):
    bq = make_bq(target="missing")
    assert promote(bq, gcs, partition_value=None) is None
    assert [c.args[0].table_id.startswith("_stage_") for c in bq.create_table.call_args_list] == [True]
    (_, config), = bq.published
    assert config.destination.table_id == "students"


def test_unpartitioned_size_check(gcs):
    bq = make_bq(target="unpartitioned", old_rows=100)
    with pytest.raises(PromotionError, match="failed size check"):
        promote(bq, gcs, partition_value=None)
    assert bq.published == []
    assert_staging_dropped(bq)


def test_unpartitioned_mode_refuses_partitioned_table(gcs):
    bq = make_bq(target="partitioned")
    with pytest.raises(PromotionError, match="replace every partition"):
        promote(bq, gcs, partition_value=None)
    bq.create_table.assert_not_called()


def test_unpartitioned_allows_grad_year_column_in_files(gcs):
    bq = make_bq(target="unpartitioned",
                 staged_schema=[*STAGED, SchemaField("grad_year", "INTEGER")])
    promote(bq, gcs, partition_value=None)
    assert len(bq.published) == 1


# ---- helpers ------------------------------------------------------------------

def test_sql_type_of_nested_fields():
    field = SchemaField("r", "RECORD", mode="REPEATED", fields=[
        SchemaField("a", "INTEGER"),
        SchemaField("b", "FLOAT", mode="REPEATED"),
        SchemaField("c", "BOOLEAN"),
    ])
    assert _sql_type(field) == "ARRAY<STRUCT<`a` INT64, `b` ARRAY<FLOAT64>, `c` BOOL>>"
