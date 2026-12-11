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
"""

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from os import getenv
from typing import Optional

import pyarrow.parquet as pq
from google.api_core.exceptions import GoogleAPICallError, NotFound
from google.cloud import bigquery, storage

from gbq_connector.utils.exceptions import PromotionError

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