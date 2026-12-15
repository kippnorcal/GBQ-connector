"""
Publish a GCS load of Parquet files into one partition of a native BigQuery
table, so one table can hold loads that arrive separately, e.g. one load per
grad year.

The Parquet files stay in Cloud Storage as the lake. Each run copies one load
into the table, replacing only its own partition:

  1. Find the .parquet files in the load's GCS folder and add up the row
     counts stored in their footers
  2. Load exactly those files into a temporary native table (it expires after
     a day and is dropped when the run ends) and check its row count matches
     the footers
  3. Check the new row count is within the allowed ratio of the rows
     currently published in the partition
  4. Write the temporary table to the partition with a query job that
     truncates only that partition, adding a load_id column (and the
     partition column). The table itself is never dropped, so table-level
     grants are kept

With partition_value=None the same steps replace a whole unpartitioned table,
for data that has no partition value.

Example:
    from gbq_connector import promote_parquet_partition, PromotionError

    try:
        previous = promote_parquet_partition(
            load_id="20261205T110000",
            bucket="my-bucket",
            prefix_root="overgrad/students/grad_year=2027",
            prod_table="my-project.overgrad.students",
            partition_value=2027,
        )
    except PromotionError as e:
        # validation failed; the partition still holds the previous load
        ...

To roll back, promote the older load again with the size check relaxed:

    promote_parquet_partition(previous, ..., min_ratio=0, max_ratio=float("inf"))

To delete old loads of a partition, keeping the published load and the loads
just before it:

    prune_partition_loads("my-bucket", "overgrad/students/grad_year=2027",
                          "my-project.overgrad.students", 2027,
                          keep=3, protect_load_ids=[previous])
"""

import logging
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from os import getenv
from typing import Optional

from google.api_core.exceptions import GoogleAPICallError, NotFound
from google.cloud import bigquery, storage

from gbq_connector.utils.exceptions import PromotionError, PruneError
from gbq_connector.workflows.promote_load import (
    _FOOTER_READ_WORKERS,
    _SAFE_NAME,
    _parquet_row_count,
)

log = logging.getLogger(__name__)

LOAD_ID_COLUMN = "load_id"
_STAGE_TTL = timedelta(days=1)
# A load job accepts at most this many source URIs
_MAX_SOURCE_URIS = 10_000
# Legacy type names in table schemas -> GoogleSQL type names for CAST
_SQL_TYPES = {"INTEGER": "INT64", "FLOAT": "FLOAT64", "BOOLEAN": "BOOL",
              "RECORD": "STRUCT"}


def _clients(project, bq_client, gcs_client):
    project = project or getenv("GBQ_PROJECT")
    return (bq_client or bigquery.Client(project=project),
            gcs_client or storage.Client(project=project))


def _check_partition_value(partition_value) -> None:
    # bool is an int subclass; True is not a grad year
    if partition_value is not None and (
        isinstance(partition_value, bool) or not isinstance(partition_value, int)
    ):
        raise ValueError(f"partition_value must be an int or None, got {partition_value!r}")


def _layout_problem(table: bigquery.Table, partition_field: str,
                    partition_value: Optional[int]) -> Optional[str]:
    """Why partition_value can't be written to the table on its own, or None.

    A partition must hold exactly one value (interval 1), or truncating it
    would also wipe the other values sharing it. With partition_value=None the
    table must not be partitioned, or truncating it would wipe every
    partition."""
    if table.table_type not in (None, "TABLE"):
        return f"{table.full_table_id or table.table_id} is a {table.table_type}, not a native table"
    rp = table.range_partitioning
    if partition_value is None:
        if rp is not None or table.time_partitioning is not None:
            return (f"{table.table_id} is partitioned, so partition_value=None would "
                    f"replace every partition")
        return None
    if rp is None or rp.field != partition_field:
        return (f"{table.table_id} is not integer-range partitioned on "
                f"{partition_field!r}")
    r = rp.range_
    if r.interval != 1:
        return (f"{table.table_id} has partition interval {r.interval}; one partition "
                f"must hold one {partition_field} (interval 1)")
    if not r.start <= partition_value < r.end:
        return (f"{partition_field}={partition_value} is outside the table's partition "
                f"range [{r.start}, {r.end})")
    return None


def _sql_type(field: bigquery.SchemaField) -> str:
    """GoogleSQL type of a schema field, for CAST(NULL AS <type>)."""
    base = _SQL_TYPES.get(field.field_type, field.field_type)
    if base == "STRUCT":
        base = "STRUCT<" + ", ".join(
            f"`{f.name}` {_sql_type(f)}" for f in field.fields) + ">"
    elif base == "RANGE" and field.range_element_type is not None:
        base = f"RANGE<{field.range_element_type.element_type}>"
    return f"ARRAY<{base}>" if field.mode == "REPEATED" else base


def _nullable(field: bigquery.SchemaField) -> bigquery.SchemaField:
    if field.mode != "REQUIRED":
        return field
    return bigquery.SchemaField.from_api_repr({**field.to_api_repr(), "mode": "NULLABLE"})


def _footer_files(gcs: storage.Client, bucket: str, prefix: str) -> tuple[list[str], int]:
    """The URIs of the .parquet files under the prefix, and the total row
    count in their footers. These exact URIs are loaded, so the count and the
    load always cover the same files (0-byte files are skipped by both)."""
    blobs = [
        blob for blob in gcs.list_blobs(bucket, prefix=prefix)
        if blob.name.lower().endswith(".parquet") and blob.size
    ]
    if not blobs:
        raise PromotionError(f"No .parquet files found in gs://{bucket}/{prefix}")
    if len(blobs) > _MAX_SOURCE_URIS:
        raise PromotionError(
            f"gs://{bucket}/{prefix} has {len(blobs)} .parquet files; a load job "
            f"accepts at most {_MAX_SOURCE_URIS}."
        )
    with ThreadPoolExecutor(max_workers=_FOOTER_READ_WORKERS) as pool:
        rows = sum(pool.map(_parquet_row_count, blobs))
    return [f"gs://{bucket}/{blob.name}" for blob in blobs], rows


def _published(bq: bigquery.Client, table: bigquery.Table, prod_table: str,
               partition_field: str, partition_value: Optional[int]) -> tuple[int, list[str]]:
    """Row count and distinct load_ids currently in the partition (or the
    whole table when partition_value is None)."""
    has_load_id = any(f.name.lower() == LOAD_ID_COLUMN for f in table.schema)
    ids = (f"ARRAY_AGG(DISTINCT `{LOAD_ID_COLUMN}` IGNORE NULLS ORDER BY `{LOAD_ID_COLUMN}`)"
           if has_load_id else "CAST([] AS ARRAY<STRING>)")
    sql = f"SELECT COUNT(*) AS n, {ids} AS ids FROM `{prod_table}`"
    params = []
    if partition_value is not None:
        sql += f" WHERE `{partition_field}` = @partition_value"
        params = [bigquery.ScalarQueryParameter("partition_value", "INT64", partition_value)]
    row = list(bq.query(sql, job_config=bigquery.QueryJobConfig(
        query_parameters=params)).result())[0]
    return row.n, list(row.ids or [])


def _publish_sql(target_schema: list, staged_schema: list, stage_id: str,
                 partition_field: str) -> tuple[str, list[str]]:
    """SELECT writing the staged rows in the target table's column order,
    with new columns last. Columns the load lacks are written as NULL.
    Returns the SQL and the names of those missing columns."""
    staged = {f.name.lower(): f for f in staged_schema}
    target_names = {f.name.lower() for f in target_schema}
    cols, missing = [], []
    for f in target_schema:
        name = f.name.lower()
        if name == partition_field.lower():
            cols.append(f"@partition_value AS `{f.name}`")
        elif name == LOAD_ID_COLUMN:
            cols.append(f"@load_id AS `{f.name}`")
        elif name in staged:
            cols.append(f"`{f.name}`")
        else:
            cols.append(f"CAST(NULL AS {_sql_type(f)}) AS `{f.name}`")
            missing.append(f.name)
    cols += [f"`{f.name}`" for f in staged_schema if f.name.lower() not in target_names]
    for name, expr in ((partition_field, "@partition_value"), (LOAD_ID_COLUMN, "@load_id")):
        if name.lower() not in target_names:
            cols.append(f"{expr} AS `{name}`")
    return f"SELECT {', '.join(cols)} FROM `{stage_id}`", missing


def promote_parquet_partition(
    load_id: str,
    bucket: str,
    prefix_root: str,
    prod_table: str,
    partition_value: Optional[int],
    *,
    partition_field: str = "grad_year",
    partition_range: tuple[int, int] = (2000, 2100),
    staging_dataset: Optional[str] = None,
    min_ratio: float = 0.75,
    max_ratio: float = 1.50,
    project: Optional[str] = None,
    bq_client: Optional[bigquery.Client] = None,
    gcs_client: Optional[storage.Client] = None,
) -> Optional[str]:
    """
    Validate a Parquet load and publish it as one partition of a native
    BigQuery table, replacing only that partition.

    Args:
        load_id:         ID of the load, e.g. "20261205T110000". Files are
                         expected at gs://<bucket>/<prefix_root>/load_id=<load_id>/
                         and must end in .parquet; other files are ignored.
                         Load IDs must sort in the order loads were written.
        bucket:          GCS bucket holding the loads.
        prefix_root:     Path inside the bucket above the load_id= folders,
                         e.g. "overgrad/students/grad_year=2027".
        prod_table:      Fully qualified native table consumers query, e.g.
                         "my-project.overgrad.students".
        partition_value: The partition to replace, e.g. 2027. None replaces
                         the whole table, which must not be partitioned.
        partition_field: INT64 column the table is partitioned on. The
                         function writes it; the Parquet files must not
                         contain it.
        partition_range: (start, end) of the integer-range partitioning used
                         when the table is created; end is exclusive. Each
                         partition holds one value.
        staging_dataset: Dataset ("dataset" or "project.dataset") for the
                         temporary table. Defaults to prod_table's dataset.
                         Must be in the same location as prod_table.
        min_ratio:       Fail if new count < min_ratio * published count.
        max_ratio:       Fail if new count > max_ratio * published count.
        project:         GCP project for clients this function creates.
                         Defaults to the GBQ_PROJECT environment variable.
        bq_client:       Optional existing BigQuery client to use.
        gcs_client:      Optional existing Cloud Storage client to use.

    Arguments after partition_value are keyword-only.

    The table gets a load_id column holding the load each row came from. In a
    partitioned table, columns new in this load are added to the table (and
    read as NULL in other partitions), and columns the load lacks are written
    as NULL. Without a partition, the table's schema is replaced with the
    load's.

    Returns:
        The load_id published in the partition before this run, or None if it
        was empty or the table did not exist.

    Raises:
        ValueError:     load_id or partition_value is not valid, or
                        partition_range is empty.
        PromotionError: The load failed validation or could not be written,
                        and was not published. The partition still holds the
                        previous load.
    """
    if not _SAFE_NAME.fullmatch(load_id):
        raise ValueError(f"load_id may only contain letters, digits and _: {load_id!r}")
    _check_partition_value(partition_value)
    start, end = partition_range
    if start >= end:
        raise ValueError(f"partition_range must be (start, end) with start < end, "
                         f"got {partition_range!r}")
    if partition_value is not None and not start <= partition_value < end:
        raise ValueError(f"partition_value {partition_value} is outside partition_range "
                         f"[{start}, {end})")

    bq, gcs = _clients(project, bq_client, gcs_client)
    target_ref = bigquery.TableReference.from_string(prod_table, default_project=bq.project)
    prod_table = f"{target_ref.project}.{target_ref.dataset_id}.{target_ref.table_id}"
    stage_dataset = bigquery.DatasetReference.from_string(
        staging_dataset or f"{target_ref.project}.{target_ref.dataset_id}",
        default_project=target_ref.project,
    )

    # ---- 1. Count rows written, from the Parquet footers -------------------
    prefix = f"{prefix_root.strip('/')}/load_id={load_id}/"
    uris, expected_rows = _footer_files(gcs, bucket, prefix)
    log.info("Parquet files in gs://%s/%s: %d, rows in footers: %d",
             bucket, prefix, len(uris), expected_rows)

    def current_target() -> Optional[bigquery.Table]:
        try:
            table = bq.get_table(target_ref)
        except NotFound:
            return None
        problem = _layout_problem(table, partition_field, partition_value)
        if problem:
            raise PromotionError(f"{problem}. Nothing was published.")
        return table

    target = current_target()  # fail on a wrong layout before loading anything

    where = "all" if partition_value is None else str(partition_value)
    stage_ref = stage_dataset.table(
        f"_stage_{target_ref.table_id}_{where}_{load_id}_{uuid.uuid4().hex[:8]}")
    stage_id = f"{stage_ref.project}.{stage_ref.dataset_id}.{stage_ref.table_id}"
    try:
        # ---- 2. Stage the load in a temporary native table -----------------
        stage = bigquery.Table(stage_ref)
        # Expires on its own if this process dies before the finally runs
        stage.expires = datetime.now(timezone.utc) + _STAGE_TTL
        bq.create_table(stage)

        parquet = bigquery.ParquetOptions()
        # Read list columns written by pyarrow as ARRAY<T> instead of nested records
        parquet.enable_list_inference = True
        load_config = bigquery.LoadJobConfig(
            source_format=bigquery.SourceFormat.PARQUET,
            write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
        )
        load_config.parquet_options = parquet
        try:
            bq.load_table_from_uri(uris, stage_ref, job_config=load_config).result()
        except GoogleAPICallError as e:
            raise PromotionError(
                f"Could not load gs://{bucket}/{prefix} into BigQuery. Nothing was "
                f"published. Cause: {e}") from e

        staged = bq.get_table(stage_ref)
        new_rows = staged.num_rows
        log.info("Rows in new load: %d", new_rows)
        if new_rows != expected_rows:
            raise PromotionError(
                f"BigQuery row count ({new_rows}) does not match the row count in the "
                f"Parquet footers ({expected_rows}) for gs://{bucket}/{prefix}. "
                f"Nothing was published."
            )
        reserved = {LOAD_ID_COLUMN}
        if partition_value is not None:
            reserved.add(partition_field.lower())
        clash = [f.name for f in staged.schema if f.name.lower() in reserved]
        if clash:
            raise PromotionError(
                f"The files in gs://{bucket}/{prefix} contain column(s) {clash}, which "
                f"promote_parquet_partition writes itself. Remove them from the files. "
                f"Nothing was published."
            )

        # ---- 3. Size check against what is published now ---------------------
        previous = None
        if target is None:
            log.info("%s does not exist yet; treating this as the first load.", prod_table)
        else:
            try:
                old_rows, old_ids = _published(bq, target, prod_table,
                                               partition_field, partition_value)
            except GoogleAPICallError as e:
                raise PromotionError(
                    f"Could not count rows published in {prod_table}, so the size "
                    f"check cannot run. Nothing was published. Cause: {e}") from e
            if old_ids:
                previous = old_ids[-1]
                if len(old_ids) > 1:
                    log.warning("%s (%s) holds rows from several loads: %s",
                                prod_table, where, old_ids)
            if not old_rows:
                log.warning("%s (%s) has 0 rows, so the size check was skipped.",
                            prod_table, where)
            else:
                ratio = new_rows / old_rows
                log.info("Published rows: %d  ratio: %.2f", old_rows, ratio)
                if not (min_ratio <= ratio <= max_ratio):
                    raise PromotionError(
                        f"Load {load_id} failed size check: {new_rows} new vs {old_rows} "
                        f"published (ratio {ratio:.2f}, allowed {min_ratio}-{max_ratio}). "
                        f"Nothing was published."
                    )

        # ---- 4. Publish -----------------------------------------------------
        params = [bigquery.ScalarQueryParameter("load_id", "STRING", load_id)]
        if partition_value is None:
            # Replace the whole table, schema included. WRITE_TRUNCATE keeps the
            # table itself, so its grants, labels and description are kept.
            sql = f"SELECT *, @load_id AS `{LOAD_ID_COLUMN}` FROM `{stage_id}`"
            config = bigquery.QueryJobConfig(
                destination=target_ref,
                write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
                query_parameters=params,
            )
        else:
            params.append(
                bigquery.ScalarQueryParameter("partition_value", "INT64", partition_value))
            if target is None:
                # Create the table first, so the partition write below is the
                # same whether or not this is the first load. A run for another
                # partition may create it at the same moment: exists_ok then
                # returns that table, whose layout is checked below.
                table = bigquery.Table(target_ref, schema=[
                    *(_nullable(f) for f in staged.schema),
                    bigquery.SchemaField(partition_field, "INT64"),
                    bigquery.SchemaField(LOAD_ID_COLUMN, "STRING"),
                ])
                table.range_partitioning = bigquery.RangePartitioning(
                    field=partition_field,
                    range_=bigquery.PartitionRange(start=start, end=end, interval=1),
                )
                bq.create_table(table, exists_ok=True)
            # Read the table again right before writing, so the column list
            # includes columns other runs added meanwhile
            target = current_target()
            if target is None:
                raise PromotionError(f"{prod_table} disappeared during promotion. "
                                     f"Nothing was published.")
            sql, missing = _publish_sql(list(target.schema), list(staged.schema),
                                        stage_id, partition_field)
            if missing:
                log.warning("Load %s has no column(s) %s; they are NULL in %s=%s.",
                            load_id, missing, partition_field, partition_value)
            config = bigquery.QueryJobConfig(
                # The decorator truncates only this partition
                destination=bigquery.TableReference(
                    bigquery.DatasetReference(target_ref.project, target_ref.dataset_id),
                    f"{target_ref.table_id}${partition_value}"),
                write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
                schema_update_options=[
                    bigquery.SchemaUpdateOption.ALLOW_FIELD_ADDITION,
                    bigquery.SchemaUpdateOption.ALLOW_FIELD_RELAXATION,
                ],
                query_parameters=params,
            )
        try:
            # client.query re-runs the job if it fails on a rate limit, e.g. when
            # runs for several partitions write the table at the same moment
            bq.query(sql, job_config=config).result()
        except GoogleAPICallError as e:
            raise PromotionError(
                f"Could not write load {load_id} to {prod_table} ({where}). Nothing "
                f"was published. Cause: {e}") from e
    finally:
        # ---- 5. Clean up ----------------------------------------------------
        try:
            bq.delete_table(stage_ref, not_found_ok=True)
        except GoogleAPICallError as e:
            log.warning("Could not drop staging table %s (it expires in a day): %s",
                        stage_id, e)

    log.info("Published: %s (%s) now holds load %s (previously %s)",
             prod_table, where, load_id, previous or "nothing")
    return previous


# ---- Pruning ----------------------------------------------------------------

def _published_load_ids(bq: bigquery.Client, prod_table: str, partition_field: str,
                        partition_value: Optional[int]) -> set[str]:
    """load_ids published in the partition. Raises PruneError if there are
    none, or the table is missing or not laid out for this partition."""
    try:
        table = bq.get_table(prod_table)
    except NotFound as e:
        raise PruneError(
            f"{prod_table} does not exist, so no load is published. Nothing was deleted."
        ) from e
    problem = _layout_problem(table, partition_field, partition_value)
    if problem:
        raise PruneError(f"{problem}. Nothing was deleted.")
    if not any(f.name.lower() == LOAD_ID_COLUMN for f in table.schema):
        raise PruneError(f"{prod_table} has no {LOAD_ID_COLUMN} column. Nothing was deleted.")

    sql = f"SELECT DISTINCT `{LOAD_ID_COLUMN}` AS load_id FROM `{prod_table}`"
    params = []
    if partition_value is not None:
        sql += f" WHERE `{partition_field}` = @partition_value"
        params = [bigquery.ScalarQueryParameter("partition_value", "INT64", partition_value)]
    try:
        rows = bq.query(sql, job_config=bigquery.QueryJobConfig(
            query_parameters=params)).result()
        ids = {row.load_id for row in rows if row.load_id is not None}
    except GoogleAPICallError as e:
        raise PruneError(f"Could not read the published load from {prod_table}. "
                         f"Nothing was deleted. Cause: {e}") from e
    if not ids:
        where = "" if partition_value is None else f" for {partition_field}={partition_value}"
        raise PruneError(f"{prod_table} has no published load{where}. Nothing was deleted.")
    return ids


def prune_partition_loads(
    bucket: str,
    prefix_root: str,
    prod_table: str,
    partition_value: Optional[int],
    *,
    partition_field: str = "grad_year",
    keep: int = 3,
    protect_load_ids: Optional[list[str]] = None,
    dry_run: bool = False,
    project: Optional[str] = None,
    bq_client: Optional[bigquery.Client] = None,
    gcs_client: Optional[storage.Client] = None,
) -> list[str]:
    """
    Delete old load folders of one partition, keeping the load published in
    it and the loads just before it.

    The rules are those of prune_parquet_loads, except that the published
    load is the load_id stored in the partition's rows (or the whole table's,
    when partition_value is None):

      - the published load is kept (every one, if the partition holds rows
        from more than one)
      - loads newer than the published one are kept
      - of the loads older than the published one, the newest keep - 1 are
        kept and the rest are deleted
      - loads in protect_load_ids are never deleted

    Args:
        bucket:           GCS bucket holding the loads.
        prefix_root:      Path inside the bucket above the load_id= folders,
                          as given to promote_parquet_partition.
        prod_table:       Fully qualified table, as given to
                          promote_parquet_partition.
        partition_value:  The partition whose loads these are, or None for
                          an unpartitioned table.
        partition_field:  Column the table is partitioned on.
        keep:             Number of loads to keep, counting the published one
                          and those older than it. At least 2, so a rollback
                          is possible.
        protect_load_ids: load_ids that must never be deleted, e.g. the one
                          promote_parquet_partition returned.
        dry_run:          Log and return what would be deleted, without
                          deleting.
        project:          GCP project for clients this function creates.
                          Defaults to the GBQ_PROJECT environment variable.
        bq_client:        Optional existing BigQuery client to use.
        gcs_client:       Optional existing Cloud Storage client to use.

    Arguments after partition_value are keyword-only.

    Returns:
        The gs:// prefixes of the load folders deleted (or that would be, on
        a dry run), oldest first.

    Raises:
        ValueError: keep is less than 2, or partition_value is not an int or
                    None.
        PruneError: The table or partition is missing, the table is not
                    partitioned as expected, the published load has no folder
                    under prefix_root, or the published load changed while
                    this ran. Nothing is deleted.
    """
    if keep < 2:
        raise ValueError(f"keep must be at least 2 so a rollback is possible, got {keep}")
    _check_partition_value(partition_value)

    root = f"{prefix_root.strip('/')}/"
    bq, gcs = _clients(project, bq_client, gcs_client)

    published = _published_load_ids(bq, prod_table, partition_field, partition_value)
    protected = published | set(protect_load_ids or [])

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
            f"{prod_table} holds load(s) {sorted(missing)}, which have no folder in "
            f"gs://{bucket}/{root}. Nothing was deleted."
        )

    newest_published = max(published)
    older = sorted((i for i in load_ids if i < newest_published), reverse=True)
    to_delete = sorted(i for i in older[keep - 1:] if i not in protected)

    log.info("Loads in gs://%s/%s: %d, published: %s, to delete: %s",
             bucket, root, len(load_ids), sorted(published), to_delete or "none")
    prefixes = [f"{root}load_id={i}/" for i in to_delete]
    if dry_run or not to_delete:
        return [f"gs://{bucket}/{p}" for p in prefixes]

    # Check the published load again right before deleting, in case a
    # promotion or rollback ran meanwhile and published one of these loads
    if _published_load_ids(bq, prod_table, partition_field, partition_value) != published:
        raise PruneError(
            f"The load published in {prod_table} changed while pruning. Nothing was "
            f"deleted; run again."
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
