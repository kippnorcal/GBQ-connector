"""Tests for prune_partition_loads.

BigQuery and Cloud Storage are mocked: a fake bucket holds load_id= folders
and records which files are deleted; the fake table reports which load_ids
a partition holds.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from google.api_core.exceptions import BadRequest, NotFound
from google.cloud import bigquery
from google.cloud.bigquery import SchemaField

from gbq_connector import PruneError, prune_partition_loads

BUCKET = "bucket"
PROD = "proj.overgrad.students"
ROOT = "overgrad/students/grad_year=2027/"
LOADS = ["20261201T110000", "20261202T110000", "20261203T110000",
         "20261204T110000", "20261205T110000", "20261206T110000"]
SCHEMA = [SchemaField("id", "INTEGER"), SchemaField("grad_year", "INTEGER"),
          SchemaField("load_id", "STRING")]


def folder(load_id):
    return f"gs://{BUCKET}/{ROOT}load_id={load_id}/"


def make_gcs(load_ids=LOADS, extra_prefixes=()):
    """A GCS client whose bucket has two files in each load folder."""
    files = {i: [f"{ROOT}load_id={i}/part-{n}.parquet" for n in range(2)]
             for i in load_ids}
    client = MagicMock()
    client.deleted = []

    def list_blobs(bucket, prefix, delimiter=None):
        assert bucket == BUCKET
        if delimiter:
            listing = MagicMock()
            listing.__iter__.return_value = iter([])
            listing.prefixes = {f"{ROOT}load_id={i}/" for i in load_ids} | set(extra_prefixes)
            return listing
        blobs = []
        for names in files.values():
            for name in names:
                if name.startswith(prefix):
                    blob = MagicMock()
                    blob.name = name
                    blobs.append(blob)
        return blobs

    client.list_blobs.side_effect = list_blobs
    client.bucket.return_value.delete_blobs.side_effect = (
        lambda blobs, on_error=None: client.deleted.extend(b.name for b in blobs)
    )
    return client


def make_table(partitioned=True, schema=SCHEMA):
    table = bigquery.Table(PROD, schema=schema)
    if partitioned:
        table.range_partitioning = bigquery.RangePartitioning(
            field="grad_year", range_=bigquery.PartitionRange(start=2000, end=2100, interval=1))
    return table


def make_bq(published=("20261205T110000",), table=None):
    """A BigQuery client whose partition holds rows from the published loads.

    published: a tuple of load_ids, or a list of tuples returned by
    successive queries (to simulate the partition changing mid-run).
    table: the table get_table returns, "missing", or None for a partitioned one.
    """
    bq = MagicMock()
    if table == "missing":
        bq.get_table.side_effect = NotFound("no table")
    else:
        bq.get_table.return_value = table or make_table()

    answers = list(published) if isinstance(published, list) else None

    def query(sql, job_config=None):
        ids = answers.pop(0) if answers is not None else published
        job = MagicMock()
        job.result.return_value = [SimpleNamespace(load_id=i) for i in ids]
        return job

    bq.query.side_effect = query
    return bq


def prune(bq, gcs, partition_value=2027, **kwargs):
    return prune_partition_loads(BUCKET, "/" + ROOT, PROD, partition_value,
                                 bq_client=bq, gcs_client=gcs, **kwargs)


def deleted_loads(gcs):
    return sorted({name.split("load_id=")[1].split("/")[0] for name in gcs.deleted})


def test_keeps_published_and_older_loads_up_to_keep():
    # Published 05; 06 is newer (in progress or failed) and kept
    gcs = make_gcs()
    bq = make_bq()
    result = prune(bq, gcs, keep=3)
    assert result == [folder("20261201T110000"), folder("20261202T110000")]
    assert deleted_loads(gcs) == ["20261201T110000", "20261202T110000"]
    assert len(gcs.deleted) == 4

    sql = bq.query.call_args.args[0]
    assert sql == (f"SELECT DISTINCT `load_id` AS load_id FROM `{PROD}` "
                   f"WHERE `grad_year` = @partition_value")
    p, = bq.query.call_args.kwargs["job_config"].query_parameters
    assert (p.name, p.value) == ("partition_value", 2027)


def test_never_deletes_newer_loads():
    gcs = make_gcs()
    # Published 03: 04-06 are newer and kept, 02 is kept, 01 is deleted
    prune(make_bq(("20261203T110000",)), gcs, keep=2)
    assert deleted_loads(gcs) == ["20261201T110000"]


def test_protect_load_ids_are_kept():
    gcs = make_gcs()
    result = prune(make_bq(), gcs, keep=2, protect_load_ids=["20261202T110000"])
    assert result == [folder("20261201T110000"), folder("20261203T110000")]


def test_every_load_in_the_partition_is_kept():
    gcs = make_gcs()
    prune(make_bq(("20261201T110000", "20261205T110000")), gcs, keep=2)
    assert deleted_loads(gcs) == ["20261202T110000", "20261203T110000"]


def test_nothing_to_delete():
    gcs = make_gcs()
    assert prune(make_bq(), gcs, keep=10) == []
    gcs.bucket.return_value.delete_blobs.assert_not_called()


def test_dry_run_deletes_nothing():
    gcs = make_gcs()
    bq = make_bq()
    result = prune(bq, gcs, keep=3, dry_run=True)
    assert result == [folder("20261201T110000"), folder("20261202T110000")]
    gcs.bucket.return_value.delete_blobs.assert_not_called()
    # No recheck needed on a dry run
    assert bq.query.call_count == 1


def test_ignores_folders_that_are_not_loads():
    gcs = make_gcs(extra_prefixes=[f"{ROOT}_tmp/", f"{ROOT}load_id=bad-id/"])
    prune(make_bq(), gcs, keep=3)
    assert deleted_loads(gcs) == ["20261201T110000", "20261202T110000"]


@pytest.mark.parametrize("keep", [0, 1])
def test_keep_must_allow_rollback(keep):
    with pytest.raises(ValueError, match="at least 2"):
        prune(make_bq(), make_gcs(), keep=keep)


def test_unpartitioned_reads_whole_table():
    gcs = make_gcs()
    bq = make_bq(table=make_table(partitioned=False))
    prune(bq, gcs, partition_value=None, keep=3)
    assert "WHERE" not in bq.query.call_args.args[0]
    assert deleted_loads(gcs) == ["20261201T110000", "20261202T110000"]


@pytest.mark.parametrize("bq, value, match", [
    (make_bq(table="missing"), 2027, "does not exist"),
    (make_bq(published=()), 2027, "no published load for grad_year=2027"),
    (make_bq(published=(), table=make_table(partitioned=False)), None,
     "no published load\\."),
    (make_bq(table=make_table(partitioned=False)), 2027, "not integer-range partitioned"),
    (make_bq(), None, "replace every partition"),
    (make_bq(table=make_table(schema=SCHEMA[:2])), 2027, "no load_id column"),
])
def test_refuses_without_published_partition(bq, value, match):
    gcs = make_gcs()
    with pytest.raises(PruneError, match=match):
        prune(bq, gcs, partition_value=value)
    assert gcs.deleted == []


def test_query_failure_deletes_nothing():
    gcs = make_gcs()
    bq = make_bq()
    bq.query.side_effect = BadRequest("boom")
    with pytest.raises(PruneError, match="Could not read the published load"):
        prune(bq, gcs)
    assert gcs.deleted == []


def test_refuses_when_published_folder_is_missing():
    gcs = make_gcs()
    with pytest.raises(PruneError, match="no folder"):
        prune(make_bq(("20261209T110000",)), gcs)
    assert gcs.deleted == []


def test_rechecks_published_load_before_deleting():
    # A rollback publishes 01 between the listing and the deletes
    gcs = make_gcs()
    bq = make_bq([("20261205T110000",), ("20261201T110000",)])
    with pytest.raises(PruneError, match="changed while pruning"):
        prune(bq, gcs, keep=3)
    assert gcs.deleted == []
    assert bq.query.call_count == 2


def test_recheck_passes_when_unchanged():
    gcs = make_gcs()
    bq = make_bq([("20261205T110000",), ("20261205T110000",)])
    prune(bq, gcs, keep=3)
    assert bq.query.call_count == 2
    assert deleted_loads(gcs) == ["20261201T110000", "20261202T110000"]
