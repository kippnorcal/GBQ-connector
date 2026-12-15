"""Tests for prune_parquet_loads.

BigQuery and Cloud Storage are mocked: a fake bucket holds load_id= folders
and records which files are deleted.
"""

from unittest.mock import MagicMock

import pytest
from google.api_core.exceptions import NotFound

from gbq_connector import PruneError, prune_parquet_loads

BUCKET = "bucket"
PROD = "proj.prod.events"
ROOT = "events/"
LOADS = ["20261201T1100", "20261202T1100", "20261203T1100",
         "20261204T1100", "20261205T1100", "20261206T1100"]


def uri(load_id):
    return f"gs://{BUCKET}/{ROOT}load_id={load_id}/*.parquet"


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
            listing.__iter__.return_value = iter([])  # no files directly under the root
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


def make_bq(source_uris=(uri("20261205T1100"),), prod="external"):
    """A BigQuery client whose prod table points at source_uris.

    source_uris: a list, or a list of lists returned by successive get_table
    calls (to simulate prod changing mid-run).
    prod: "external", "missing" or "native".
    """
    bq = MagicMock()
    if prod == "missing":
        bq.get_table.side_effect = NotFound("no table")
        return bq

    def table(uris):
        t = MagicMock()
        if prod == "native":
            t.external_data_configuration = None
        else:
            t.external_data_configuration.source_uris = list(uris)
        return t

    if source_uris and isinstance(source_uris[0], list):
        bq.get_table.side_effect = [table(u) for u in source_uris]
    else:
        bq.get_table.return_value = table(source_uris)
    return bq


def prune(bq, gcs, **kwargs):
    return prune_parquet_loads(BUCKET, "/events/", PROD,
                               bq_client=bq, gcs_client=gcs, **kwargs)


def deleted_loads(gcs):
    return sorted({name.split("load_id=")[1].split("/")[0] for name in gcs.deleted})


def test_keeps_published_and_older_loads_up_to_keep():
    # Published 05; 06 is newer (in progress or failed) and kept
    gcs = make_gcs()
    result = prune(make_bq(), gcs, keep=3)
    assert result == [folder("20261201T1100"), folder("20261202T1100")]
    assert deleted_loads(gcs) == ["20261201T1100", "20261202T1100"]
    # Every file in a deleted folder is deleted
    assert len(gcs.deleted) == 4


def test_never_deletes_newer_loads():
    gcs = make_gcs()
    # Published 03: 04-06 are newer and kept, 02 is kept, 01 is deleted
    prune(make_bq([uri("20261203T1100")]), gcs, keep=2)
    assert deleted_loads(gcs) == ["20261201T1100"]


def test_protect_uris_are_kept():
    gcs = make_gcs()
    result = prune(make_bq(), gcs, keep=2,
                   protect_uris=[uri("20261202T1100")])
    assert result == [folder("20261201T1100"), folder("20261203T1100")]
    assert "20261202T1100" not in deleted_loads(gcs)


def test_protect_uris_outside_root_are_ignored():
    gcs = make_gcs()
    prune(make_bq(), gcs, keep=3,
          protect_uris=["gs://other/events/load_id=20261201T1100/*.parquet"])
    assert deleted_loads(gcs) == ["20261201T1100", "20261202T1100"]


def test_every_load_prod_points_at_is_kept():
    gcs = make_gcs()
    prune(make_bq([uri("20261201T1100"), uri("20261205T1100")]), gcs, keep=2)
    assert deleted_loads(gcs) == ["20261202T1100", "20261203T1100"]


def test_nothing_to_delete():
    gcs = make_gcs()
    assert prune(make_bq(), gcs, keep=10) == []
    gcs.bucket.return_value.delete_blobs.assert_not_called()


def test_dry_run_deletes_nothing():
    gcs = make_gcs()
    result = prune(make_bq(), gcs, keep=3, dry_run=True)
    assert result == [folder("20261201T1100"), folder("20261202T1100")]
    gcs.bucket.return_value.delete_blobs.assert_not_called()


def test_ignores_folders_that_are_not_loads():
    gcs = make_gcs(extra_prefixes=[f"{ROOT}_tmp/", f"{ROOT}load_id=bad-id/"])
    prune(make_bq(), gcs, keep=3)
    assert deleted_loads(gcs) == ["20261201T1100", "20261202T1100"]


@pytest.mark.parametrize("keep", [0, 1])
def test_keep_must_allow_rollback(keep):
    with pytest.raises(ValueError, match="at least 2"):
        prune(make_bq(), make_gcs(), keep=keep)


@pytest.mark.parametrize("prod, match", [
    ("missing", "does not exist"),
    ("native", "not an external table"),
])
def test_refuses_without_external_prod(prod, match):
    gcs = make_gcs()
    with pytest.raises(PruneError, match=match):
        prune(make_bq(prod=prod), gcs)
    assert gcs.deleted == []


@pytest.mark.parametrize("source_uris", [
    [],
    ["gs://other-bucket/events/load_id=20261205T1100/*.parquet"],
    ["gs://bucket/other/load_id=20261205T1100/*.parquet"],
    [uri("20261205T1100"), "gs://bucket/elsewhere/*.parquet"],
])
def test_refuses_when_prod_is_not_under_root(source_uris):
    gcs = make_gcs()
    with pytest.raises(PruneError, match="not all load folders"):
        prune(make_bq(source_uris), gcs)
    assert gcs.deleted == []


def test_refuses_when_published_folder_is_missing():
    gcs = make_gcs()
    with pytest.raises(PruneError, match="no folder"):
        prune(make_bq([uri("20261209T1100")]), gcs)
    assert gcs.deleted == []


def test_refuses_when_prod_changes_mid_run():
    # A rollback repoints prod at 01 between the listing and the deletes
    gcs = make_gcs()
    bq = make_bq([[uri("20261205T1100")], [uri("20261201T1100")]])
    with pytest.raises(PruneError, match="changed while pruning"):
        prune(bq, gcs, keep=3)
    assert gcs.deleted == []
