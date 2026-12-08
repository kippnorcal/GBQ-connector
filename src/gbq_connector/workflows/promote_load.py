"""
Promote a new GCS load to production by repointing a BigQuery external table.

Steps:
  1. Count the files in the new load's GCS prefix (one file = one record)
  2. Validate the new files through a temporary external table that exists
     only inside the query job (no permanent candidate table is created):
     BigQuery row count must match the file count, and the new count must be
     within the allowed ratio of the currently published count
  3. Repoint the prod external table at the new prefix with an in-place
     metadata update, so table-level grants are kept

Example:
    from promote_load import promote_load, PromotionError

    try:
        promote_load(
            load_id="20261205T1100",
            project="my-project",
            bucket="my-bucket",
            prefix_root="events",
            prod_table="my-project.prod.events",
            schema_path="events_schema.json",
        )
    except PromotionError as e:
        # validation failed; prod still points at the previous load
        ...
"""

import logging
import re

from google.api_core.exceptions import NotFound
from google.cloud import bigquery, storage

from gbq_connector.utils.exceptions import PromotionError

log = logging.getLogger(__name__)

_SAFE_NAME = re.compile(r"[A-Za-z0-9_]+")


def promote_load(
    load_id: str,
    project: str,
    bucket: str,
    prefix_root: str,
    prod_table: str,
    schema_path: str,
    min_ratio: float = 0.75,
    max_ratio: float = 1.50,
    source_format: str = "NEWLINE_DELIMITED_JSON",
) -> list:
    """
    Validate a new load and publish it by repointing the prod external table.

    Args:
        load_id:       ID of the new load, e.g. "20261205T1100". Files are
                       expected at gs://<bucket>/<prefix_root>/load_id=<load_id>/
        project:       GCP project for the BigQuery and GCS clients.
        bucket:        GCS bucket holding the loads.
        prefix_root:   Path inside the bucket above the load_id= folders.
        prod_table:    Fully qualified external table consumers query,
                       e.g. "my-project.prod.events".
        schema_path:   Path to the BigQuery JSON schema file.
        min_ratio:     Fail if new count < min_ratio * published count.
        max_ratio:     Fail if new count > max_ratio * published count.
        source_format: External table format of the files.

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
    new_uris = [f"gs://{bucket}/{prefix}*"]

    bq = bigquery.Client(project=project)
    gcs = storage.Client(project=project)

    schema = bq.schema_from_json(schema_path)

    # ---- 1. Count files in the new load ------------------------------------
    file_count = 0
    for blob in gcs.list_blobs(bucket, prefix=prefix):
        name = blob.name.rsplit("/", 1)[-1]
        # Skip folder placeholders, marker files (_SUCCESS etc.) and empty files
        if not name or name.startswith("_") or blob.size == 0:
            continue
        file_count += 1

    log.info("Files in gs://%s/%s: %d", bucket, prefix, file_count)
    if file_count == 0:
        raise PromotionError(f"No data files found in gs://{bucket}/{prefix}")

    # ---- 2. Validate through a temporary external table --------------------
    ext = bigquery.ExternalConfig(source_format)
    ext.source_uris = new_uris
    ext.schema = schema
    ext.max_bad_records = 0            # any malformed file fails the count query

    job_config = bigquery.QueryJobConfig(table_definitions={"candidate": ext})
    new_rows = list(
        bq.query("SELECT COUNT(*) AS n FROM candidate", job_config=job_config).result()
    )[0].n
    log.info("Rows in new load: %d", new_rows)

    if new_rows != file_count:
        raise PromotionError(
            f"Row count ({new_rows}) does not match file count ({file_count}) "
            f"for gs://{bucket}/{prefix}. Nothing was published."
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

        old_rows = list(bq.query(f"SELECT COUNT(*) AS n FROM `{prod_table}`").result())[0].n
        if old_rows:
            ratio = new_rows / old_rows
            log.info("Published rows: %d  ratio: %.2f", old_rows, ratio)
            if not (min_ratio <= ratio <= max_ratio):
                raise PromotionError(
                    f"Load {load_id} failed size check: {new_rows} new vs {old_rows} "
                    f"published (ratio {ratio:.2f}, allowed {min_ratio}-{max_ratio}). "
                    f"Nothing was published."
                )

    # ---- 3. Publish --------------------------------------------------------
    new_ext = bigquery.ExternalConfig(source_format)
    new_ext.source_uris = new_uris
    new_ext.max_bad_records = 0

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