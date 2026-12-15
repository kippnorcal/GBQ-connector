"""
Promote a new GCS load of Parquet files to production by repointing a
BigQuery external table.

Steps:
  1. Find the .parquet files in the new load's GCS prefix and add up the row
     counts stored in their footers
  2. Validate the new files through a temporary external table that exists
     only inside the query job (no permanent candidate table is created):
     BigQuery row count must match the footer total, and the new count must
     be within the allowed ratio of the currently published count
  3. Repoint the prod external table at the new prefix with an in-place
     metadata update, so table-level grants are kept

Example:
    from gbq_connector import promote_parquet_load, PromotionError

    try:
        promote_parquet_load(
            load_id="20261205T1100",
            bucket="my-bucket",
            prefix_root="events",
            prod_table="my-project.prod.events",
            schema_path="events_schema.json",   # optional
            project="my-project",               # optional, else GBQ_PROJECT
        )
    except PromotionError as e:
        # validation failed; prod still points at the previous load
        ...

To undo a promotion, pass the URIs it returned to rollback_parquet_load:

    previous = promote_parquet_load(...)
    rollback_parquet_load("my-project.prod.events", previous)

To delete old loads after a promotion, keeping the published load and the
loads just before it:

    prune_parquet_loads("my-bucket", "events", "my-project.prod.events",
                        keep=3, protect_uris=previous)
"""

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from os import getenv
from typing import Optional

import pyarrow.parquet as pq
from google.api_core.exceptions import GoogleAPICallError, NotFound
from google.cloud import bigquery, storage

from gbq_connector.utils.exceptions import PromotionError, PruneError

log = logging.getLogger(__name__)

_SAFE_NAME = re.compile(r"[A-Za-z0-9_]+")
_FOOTER_READ_WORKERS = 8


def _parquet_config(uris: list[str]) -> bigquery.ExternalConfig:
    """External table config for the Parquet files at the given URIs."""
    ext = bigquery.ExternalConfig(bigquery.ExternalSourceFormat.PARQUET)
    ext.source_uris = uris
    options = bigquery.ParquetOptions()
    # Read list columns written by pyarrow as ARRAY<T> instead of nested records
    options.enable_list_inference = True
    ext.parquet_options = options
    return ext


def _schema_from_files(bq: bigquery.Client, ext: bigquery.ExternalConfig) -> list:
    """The schema BigQuery reads from the files of an external config.
    LIMIT 0 reads no rows."""
    job_config = bigquery.QueryJobConfig(table_definitions={"files": ext})
    return list(
        bq.query("SELECT * FROM files LIMIT 0", job_config=job_config).result().schema
    )


def _parquet_row_count(blob: storage.Blob) -> int:
    """Row count from a Parquet file's footer, without reading its data."""
    try:
        with blob.open("rb") as f:
            return pq.read_metadata(f).num_rows
    except Exception as e:
        raise PromotionError(
            f"Could not read Parquet footer of gs://{blob.bucket.name}/{blob.name}: {e}"
        ) from e


def promote_parquet_load(
    load_id: str,
    bucket: str,
    prefix_root: str,
    prod_table: str,
    *,
    schema_path: Optional[str] = None,
    project: Optional[str] = None,
    min_ratio: float = 0.75,
    max_ratio: float = 1.50,
    bq_client: Optional[bigquery.Client] = None,
    gcs_client: Optional[storage.Client] = None,
) -> list[str]:
    """
    Validate a new Parquet load and publish it by repointing the prod
    external table.

    Args:
        load_id:       ID of the new load, e.g. "20261205T1100". Files are
                       expected at gs://<bucket>/<prefix_root>/load_id=<load_id>/
                       and must end in .parquet; other files are ignored.
        bucket:        GCS bucket holding the loads.
        prefix_root:   Path inside the bucket above the load_id= folders.
        prod_table:    Fully qualified external table consumers query,
                       e.g. "my-project.prod.events".
        schema_path:   Optional path to a BigQuery JSON schema file. If not
                       given, the schema is read from the Parquet files, and
                       prod's schema is replaced with it on every promotion.
        project:       GCP project for clients this function creates. Defaults
                       to the GBQ_PROJECT environment variable, then to the
                       project of the default credentials. Ignored for a
                       client passed in.
        min_ratio:     Fail if new count < min_ratio * published count.
        max_ratio:     Fail if new count > max_ratio * published count.
        bq_client:     Optional existing BigQuery client to use.
        gcs_client:    Optional existing Cloud Storage client to use.

    Arguments after prod_table are keyword-only.

    Returns:
        The source URIs prod pointed at before this run (empty on the first
        load). Keep these if you want to be able to roll back.

    Raises:
        ValueError:     load_id contains unexpected characters.
        PromotionError: The load failed validation and was not published.
    """
    if not _SAFE_NAME.fullmatch(load_id):
        raise ValueError(f"load_id may only contain letters, digits and _: {load_id!r}")

    prefix = f"{prefix_root.strip('/')}/load_id={load_id}/"
    # Match only .parquet files: BigQuery fails on anything else it is pointed
    # at, such as an empty _SUCCESS marker
    new_uris = [f"gs://{bucket}/{prefix}*.parquet"]

    project = project or getenv("GBQ_PROJECT")
    bq = bq_client or bigquery.Client(project=project)
    gcs = gcs_client or storage.Client(project=project)

    schema = bq.schema_from_json(schema_path) if schema_path else None

    # ---- 1. Count rows written, from the Parquet footers -------------------
    # Select exactly the files the *.parquet URI will match
    blobs = [
        blob for blob in gcs.list_blobs(bucket, prefix=prefix)
        if blob.name.lower().endswith(".parquet") and blob.size
    ]
    if not blobs:
        raise PromotionError(f"No .parquet files found in gs://{bucket}/{prefix}")

    with ThreadPoolExecutor(max_workers=_FOOTER_READ_WORKERS) as pool:
        expected_rows = sum(pool.map(_parquet_row_count, blobs))

    log.info("Parquet files in gs://%s/%s: %d, rows in footers: %d",
             bucket, prefix, len(blobs), expected_rows)

    # ---- 2. Validate through a temporary external table --------------------
    ext = _parquet_config(new_uris)
    if schema is not None:
        ext.schema = schema

    job_config = bigquery.QueryJobConfig(table_definitions={"candidate": ext})

    if schema is None:
        # No schema given: take the one BigQuery reads from the Parquet files,
        # so prod is published with the new load's schema rather than keeping
        # whatever schema it had before
        schema = _schema_from_files(bq, ext)

    new_rows = list(
        bq.query("SELECT COUNT(*) AS n FROM candidate", job_config=job_config).result()
    )[0].n
    log.info("Rows in new load: %d", new_rows)

    if new_rows != expected_rows:
        raise PromotionError(
            f"BigQuery row count ({new_rows}) does not match the row count in the "
            f"Parquet footers ({expected_rows}) for gs://{bucket}/{prefix}. "
            f"Nothing was published."
        )

    try:
        prod = bq.get_table(prod_table)
    except NotFound:
        prod = None
        log.info("%s does not exist yet; treating this as the first load.", prod_table)

    previous_uris = []
    if prod is not None:
        if prod.external_data_configuration is None:
            raise PromotionError(f"{prod_table} exists but is not an external table.")
        previous_uris = list(prod.external_data_configuration.source_uris)

        try:
            old_rows = list(
                bq.query(f"SELECT COUNT(*) AS n FROM `{prod_table}`").result()
            )[0].n
        except GoogleAPICallError as e:
            # e.g. the files prod points at were deleted or moved
            raise PromotionError(
                f"Could not count rows in {prod_table} (currently pointing at "
                f"{previous_uris}), so the size check cannot run. Nothing was "
                f"published. Cause: {e}"
            ) from e
        if not old_rows:
            log.warning("%s has 0 rows, so the size check was skipped.", prod_table)
        else:
            ratio = new_rows / old_rows
            log.info("Published rows: %d  ratio: %.2f", old_rows, ratio)
            if not (min_ratio <= ratio <= max_ratio):
                raise PromotionError(
                    f"Load {load_id} failed size check: {new_rows} new vs {old_rows} "
                    f"published (ratio {ratio:.2f}, allowed {min_ratio}-{max_ratio}). "
                    f"Nothing was published."
                )

    # ---- 3. Publish --------------------------------------------------------
    new_ext = _parquet_config(new_uris)

    if prod is None:
        table = bigquery.Table(prod_table, schema=schema)
        table.external_data_configuration = new_ext
        bq.create_table(table)
    else:
        # Patch the existing table in place rather than replacing it, so
        # table-level IAM grants, labels and description are kept. The etag
        # from get_table makes this fail if someone changed the table since.
        prod.external_data_configuration = new_ext
        prod.schema = schema
        bq.update_table(prod, ["external_data_configuration", "schema"])

    log.info("Published: %s now points to %s (previously %s)",
             prod_table, new_uris, previous_uris or "nothing")
    return previous_uris


def rollback_parquet_load(
    prod_table: str,
    previous_uris: list[str],
    *,
    schema_path: Optional[str] = None,
    project: Optional[str] = None,
    bq_client: Optional[bigquery.Client] = None,
) -> list[str]:
    """
    Point the prod external table back at the files it used before a
    promotion. No validation is run: the previous files were validated when
    they were promoted.

    Args:
        prod_table:    Fully qualified external table, as given to
                       promote_parquet_load.
        previous_uris: The list promote_parquet_load returned.
        schema_path:   Optional path to a BigQuery JSON schema file. If not
                       given, the schema is read from the previous files.
        project:       GCP project for a client this function creates.
                       Defaults to the GBQ_PROJECT environment variable.
        bq_client:     Optional existing BigQuery client to use.

    Arguments after previous_uris are keyword-only.

    Returns:
        The source URIs prod pointed at before the rollback.

    Raises:
        ValueError: previous_uris is empty (the promotion was the first
                    load, so there is nothing to roll back to), or prod is
                    not an external table.
        google.api_core.exceptions.NotFound: prod_table does not exist, or
                    the previous files have been deleted.
    """
    if not previous_uris:
        raise ValueError(
            f"No previous URIs given for {prod_table}; there is nothing to roll back to."
        )

    project = project or getenv("GBQ_PROJECT")
    bq = bq_client or bigquery.Client(project=project)

    prod = bq.get_table(prod_table)
    if prod.external_data_configuration is None:
        raise ValueError(f"{prod_table} is not an external table.")
    replaced_uris = list(prod.external_data_configuration.source_uris)

    ext = _parquet_config(list(previous_uris))
    schema = (
        bq.schema_from_json(schema_path) if schema_path else _schema_from_files(bq, ext)
    )

    # Same in-place update as promotion, so grants, labels and description
    # are kept and a concurrent change makes this fail
    prod.external_data_configuration = ext
    prod.schema = schema
    bq.update_table(prod, ["external_data_configuration", "schema"])

    log.info("Rolled back: %s now points to %s (was %s)",
             prod_table, previous_uris, replaced_uris)
    return replaced_uris

def _load_ids(uris: list[str], bucket: str, root: str) -> set[str]:
    """load_ids of the URIs that point inside gs://<bucket>/<root>load_id=<id>/."""
    pattern = re.compile(
        rf"gs://{re.escape(bucket)}/{re.escape(root)}load_id=({_SAFE_NAME.pattern})/"
    )
    ids = set()
    for uri in uris:
        match = pattern.match(uri)
        if match:
            ids.add(match.group(1))
    return ids


def _published_load_ids(bq: bigquery.Client, prod_table: str,
                        bucket: str, root: str) -> set[str]:
    """load_ids prod points at. Raises PruneError unless every source URI of
    prod is a load folder under the root."""
    try:
        prod = bq.get_table(prod_table)
    except NotFound as e:
        raise PruneError(
            f"{prod_table} does not exist, so no load is published. Nothing was deleted."
        ) from e
    if prod.external_data_configuration is None:
        raise PruneError(f"{prod_table} is not an external table. Nothing was deleted.")

    uris = list(prod.external_data_configuration.source_uris)
    ids = _load_ids(uris, bucket, root)
    if not uris or any(not _load_ids([u], bucket, root) for u in uris):
        raise PruneError(
            f"{prod_table} points at {uris}, which are not all load folders under "
            f"gs://{bucket}/{root}. Nothing was deleted."
        )
    return ids


def prune_parquet_loads(
    bucket: str,
    prefix_root: str,
    prod_table: str,
    *,
    keep: int = 3,
    protect_uris: Optional[list[str]] = None,
    dry_run: bool = False,
    project: Optional[str] = None,
    bq_client: Optional[bigquery.Client] = None,
    gcs_client: Optional[storage.Client] = None,
) -> list[str]:
    """
    Delete old load folders, keeping the load prod points at and the loads
    just before it.

    Loads are ordered by load_id compared as text, so load_ids must sort in
    the order they were written (e.g. "20261205T1100"). Taking the newest
    load prod points at as the published load:

      - the published load, and any load prod points at, is kept
      - loads newer than the published one are kept: they may be in progress,
        or failed loads worth looking at
      - of the loads older than the published one, the newest keep - 1 are
        kept and the rest are deleted
      - loads in protect_uris are never deleted

    Nothing records which past loads passed validation, so an older load that
    failed counts towards keep. Pass the URIs promote_parquet_load returned as
    protect_uris to be sure the load a rollback would go back to is kept.

    Args:
        bucket:       GCS bucket holding the loads.
        prefix_root:  Path inside the bucket above the load_id= folders, as
                      given to promote_parquet_load.
        prod_table:   Fully qualified external table, as given to
                      promote_parquet_load.
        keep:         Number of loads to keep, counting the published one and
                      those older than it. At least 2, so a rollback is
                      possible.
        protect_uris: Source URIs whose load folders must never be deleted,
                      e.g. the list promote_parquet_load returned.
        dry_run:      Log and return what would be deleted, without deleting.
        project:      GCP project for clients this function creates. Defaults
                      to the GBQ_PROJECT environment variable.
        bq_client:    Optional existing BigQuery client to use.
        gcs_client:   Optional existing Cloud Storage client to use.

    Arguments after prod_table are keyword-only.

    Returns:
        The gs:// prefixes of the load folders deleted (or that would be, on
        a dry run), oldest first.

    Raises:
        ValueError: keep is less than 2.
        PruneError: prod does not exist, is not an external table, does not
                    point at a load folder under prefix_root, points at a
                    folder that is not in the bucket, or changed while this
                    ran. Nothing is deleted.
    """
    if keep < 2:
        raise ValueError(f"keep must be at least 2 so a rollback is possible, got {keep}")

    root = f"{prefix_root.strip('/')}/"
    project = project or getenv("GBQ_PROJECT")
    bq = bq_client or bigquery.Client(project=project)
    gcs = gcs_client or storage.Client(project=project)

    published = _published_load_ids(bq, prod_table, bucket, root)
    protected = published | _load_ids(list(protect_uris or []), bucket, root)

    # List the load_id= folders directly under the root. With a delimiter,
    # the folder names come in listing.prefixes, not as items.
    listing = gcs.list_blobs(bucket, prefix=root, delimiter="/")
    # Read every page: prefixes is filled in only as the iterator is consumed.
    for _ in listing:
        pass
    folder = re.compile(rf"{re.escape(root)}load_id=({_SAFE_NAME.pattern})/")
    load_ids = {
        m.group(1) for m in (folder.fullmatch(p) for p in listing.prefixes) if m
    }

    missing = published - load_ids
    if missing:
        raise PruneError(
            f"{prod_table} points at load(s) {sorted(missing)}, which have no folder "
            f"in gs://{bucket}/{root}. Nothing was deleted."
        )

    newest_published = max(published)
    older = sorted((i for i in load_ids if i < newest_published), reverse=True)
    to_delete = sorted(i for i in older[keep - 1:] if i not in protected)

    log.info("Loads in gs://%s/%s: %d, published: %s, to delete: %s",
             bucket, root, len(load_ids), sorted(published), to_delete or "none")
    prefixes = [f"{root}load_id={i}/" for i in to_delete]
    if dry_run or not to_delete:
        return [f"gs://{bucket}/{p}" for p in prefixes]

    # Check prod again right before deleting, in case a promotion or rollback
    # ran meanwhile and pointed it at one of these folders
    if _published_load_ids(bq, prod_table, bucket, root) != published:
        raise PruneError(
            f"{prod_table} changed while pruning. Nothing was deleted; run again."
        )

    gcs_bucket = gcs.bucket(bucket)
    deleted = []
    for prefix in prefixes:
        blobs = list(gcs.list_blobs(bucket, prefix=prefix))
        # on_error: a file already deleted by someone else is not a failure
        gcs_bucket.delete_blobs(blobs, on_error=lambda blob: None)
        deleted.append(f"gs://{bucket}/{prefix}")
        log.info("Deleted %d files in gs://%s/%s", len(blobs), bucket, prefix)
    return deleted
