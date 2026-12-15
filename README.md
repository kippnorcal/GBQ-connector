# GBQ-connector

A Python package that wraps common tasks in Google BigQuery, Google Cloud Storage
and dbt Cloud.

## Overview

GBQ-connector is maintained by the KIPP NorCal data team. KIPP NorCal's data
pipelines use it to connect to the organization's data warehouse in Google
BigQuery: to load data into Cloud Storage and BigQuery, read it back, and start
the dbt Cloud jobs that build the warehouse models.

Rather than each pipeline setting up its own Google and dbt clients, they import
this package, so authentication, project settings and load logic are written once
and behave the same everywhere.

## Requirements

- **Python 3.11 or later**
- **Google Cloud credentials.** The clients use
  [Application Default Credentials](https://cloud.google.com/docs/authentication/application-default-credentials):
  a service account key file named by `GOOGLE_APPLICATION_CREDENTIALS`, or
  `gcloud auth application-default login` for local development. The account needs
  access to the BigQuery datasets and Cloud Storage buckets you work with.
- **dbt Cloud access** (only for `DbtClient`): a personal access token for the
  dbt Cloud account.

Python dependencies (installed automatically): `google-cloud-bigquery`,
`google-cloud-storage`, `google-auth`, `pyarrow`, `pandas`, `pandas-gbq`,
`db-dtypes`, `requests` and `pytz`.

### Installation

Install using pip:

```bash
pip install gbq-connector
```

### Environment variables

| Variable | Used by | Purpose |
| --- | --- | --- |
| `GBQ_PROJECT` | `BigQueryClient`, `CloudStorageClient`, promotion workflows | Default GCP project when none is passed in |
| `GOOGLE_APPLICATION_CREDENTIALS` | Google clients | Path to a service account key file |
| `DBT_BASE_URL` | `DbtClient` | dbt Cloud API base URL, ending in `/` (e.g. `https://cloud.getdbt.com/api/v2/accounts/`) |
| `DBT_ACCOUNT_ID` | `DbtClient` | dbt Cloud account ID |
| `DBT_JOB_ID` | `DbtClient` | Default job to run |
| `DBT_PERSONAL_ACCESS_TOKEN` | `DbtClient` | Token sent with each API request |

## Clients

```python
from gbq_connector import BigQueryClient, CloudStorageClient, DbtClient
```

### BigQueryClient

Reads and writes BigQuery tables as pandas DataFrames. Methods take a table name
and dataset; the project defaults to `GBQ_PROJECT` and can be overridden per call.

| Method | What it does |
| --- | --- |
| `query(sql)` | Runs a query and returns a DataFrame, or `None` if there are no rows |
| `get_table_as_df(table, dataset)` | Returns a whole table as a DataFrame |
| `create_table(table, dataset, df)` | Creates a table from a DataFrame |
| `insert_df_into_table(table, dataset, df)` | Appends a DataFrame to a table |
| `truncate_load(table, dataset, df)` | Empties a table, then loads the DataFrame |
| `merge_df_into_table(table, dataset, df, id_col)` | Updates rows that match on `id_col`, adds new ones, and reloads the table |

```python
bq = BigQueryClient()
df = bq.query("SELECT * FROM `my-project.my_dataset.students` LIMIT 10")
bq.insert_df_into_table("students", "my_dataset", new_rows)
```

### CloudStorageClient

Uploads, lists, copies and deletes files in Cloud Storage buckets.

| Method | What it does |
| --- | --- |
| `load_file_to_cloud(bucket, blob, file)` | Uploads a file |
| `load_in_memory_file_to_cloud(bucket, blob, file_object)` | Uploads an in-memory `BytesIO` |
| `load_dataframe_to_cloud_as_csv(bucket, blob, df)` | Writes a DataFrame as CSV |
| `load_dataframe_to_cloud_as_parquet(bucket, blob, df, as_strings=False)` | Writes a DataFrame as Parquet, optionally with every column as string |
| `get_csv_blob_as_dataframe(bucket, blob)` | Reads a CSV file into a DataFrame |
| `list_blobs(bucket, folder_prefix, file_extension=None)` | Lists files in a folder, optionally by extension |
| `copy_folder(source_bucket, source_prefix, destination_prefix, ...)` | Copies (or with `move=True`, moves) a folder, optionally to another bucket and in parallel |
| `delete_file(bucket, blob)` / `delete_folder(bucket, prefix)` | Deletes a file or everything under a folder |

```python
gcs = CloudStorageClient()
gcs.load_dataframe_to_cloud_as_parquet("my-bucket", "events/load_id=20261205T1100/part-0.parquet", df)
```

### DbtClient

Starts dbt Cloud jobs through the dbt Cloud API. Settings come from the `DBT_*`
environment variables; when `DBT_ACCOUNT_ID` or `DBT_JOB_ID` is set, it takes
precedence over the value passed to the constructor.

```python
dbt = DbtClient()
dbt.run_job()               # runs DBT_JOB_ID
dbt.run_job(job_id=12345)   # runs another job
```

`run_job` returns `True` if dbt Cloud accepted the run. It does not wait for the
job to finish.
## Promoting a Parquet load

`promote_parquet_load` publishes a new load of Parquet files in Cloud Storage by
repointing a BigQuery external table at it. Before publishing, it checks that:

- BigQuery reads the same number of rows as the Parquet file footers record
- the new row count is within `min_ratio`–`max_ratio` (default 0.75–1.5) of the
  count currently published

If a check fails it raises `PromotionError` and prod is left unchanged. The
table is updated in place, so its grants, labels and description are kept.

```python
from gbq_connector import PromotionError, promote_parquet_load, rollback_parquet_load

try:
    previous = promote_parquet_load(
        load_id="20261205T1100",          # files at gs://my-bucket/events/load_id=20261205T1100/
        bucket="my-bucket",
        prefix_root="events",
        prod_table="my-project.prod.events",
        schema_path="events_schema.json",  # optional; else read from the files
    )
except PromotionError as e:
    ...  # prod still points at the previous load

# Undo the promotion
rollback_parquet_load("my-project.prod.events", previous)
```

`project` defaults to the `GBQ_PROJECT` environment variable. Existing clients can
be passed as `bq_client` and `gcs_client`.

### Deleting old loads

Loads stay in Cloud Storage until they are deleted. After a successful promotion,
`prune_parquet_loads` deletes old `load_id=` folders:

```python
from gbq_connector import prune_parquet_loads

prune_parquet_loads(
    "my-bucket", "events", "my-project.prod.events",
    keep=3,                 # the published load + the 2 loads before it
    protect_uris=previous,  # never delete the load a rollback goes back to
    dry_run=True,           # log and return what would be deleted
)
```

What it keeps:

- the load prod points at, and every load newer than it (in progress or failed)
- the newest `keep - 1` loads older than the published one (`keep` is at least 2)
- any load in `protect_uris`

Loads are ordered by `load_id` compared as text, so load IDs must sort in the
order they were written, as timestamps like `20261205T1100` do. Nothing records
which past loads passed validation, so an older load that failed still counts
towards `keep`. Passing `protect_uris=previous` makes sure the rollback target is
kept anyway.

If prod does not exist, is not an external table, points somewhere other than a
load folder under `prefix_root`, or changes while the function runs, it raises
`PruneError` and deletes nothing. It returns the `gs://` folders it deleted.

Run it separately from `promote_parquet_load`, so a failed delete never looks
like a failed promotion. Don't use an age-based lifecycle rule on the bucket
instead: if loads stop arriving for longer than its window, it deletes the files
prod is serving.

## Promoting a load into one partition

`promote_parquet_load` points a table at one load. When separate loads should
land in one table, such as one load per grad year, use
`promote_parquet_partition`. It copies the load into a native BigQuery table that
is integer-range partitioned on `partition_field`, replacing only that load's
partition. The Parquet files stay in Cloud Storage.

```python
from gbq_connector import PromotionError, promote_parquet_partition

try:
    previous = promote_parquet_partition(
        "20261205T110000",                      # load_id
        "my-bucket",                            # bucket
        "overgrad/students/grad_year=2027",     # prefix_root, above load_id=
        "my-project.overgrad.students",         # prod_table
        2027,                                   # partition_value
        partition_field="grad_year",            # the default
    )
except PromotionError as e:
    ...  # the 2027 partition still holds the previous load
```

Each run:

1. adds up the row counts in the Parquet footers under
   `gs://<bucket>/<prefix_root>/load_id=<load_id>/`
2. loads exactly those files into a temporary table (in `staging_dataset`,
   default the table's own dataset; it expires after a day and is dropped when
   the run ends, pass or fail) and checks that BigQuery read the same number of rows
3. checks that the new count is within `min_ratio`–`max_ratio` of the rows now in
   the partition. If the partition is empty, the check is skipped and a warning
   is logged
4. writes the rows to `prod_table$<partition_value>`, replacing that partition
   only. A `load_id` column records the load each row came from, and the function
   fills in the partition column itself, so the Parquet files must contain
   neither. The table is never dropped, so its grants, labels and description
   are kept.

On the first load it creates the table, partitioned on `partition_field` over
`partition_range` (default `(2000, 2100)`, end exclusive, one value per
partition). Runs for different partitions can run at the same time, including
the first run that creates the table. Don't run two loads of the same partition
at once.

Columns new in a load are added to the table and read as `NULL` in other
partitions. Columns a load lacks are written as `NULL` in its partition and
logged as a warning. A column whose type changes fails the write with
`PromotionError`.

It returns the `load_id` the partition held before (or `None`). To roll back,
promote that load again with the size check relaxed:

```python
promote_parquet_partition(previous, "my-bucket", "overgrad/students/grad_year=2027",
                          "my-project.overgrad.students", 2027,
                          min_ratio=0, max_ratio=float("inf"))
```

With `partition_value=None` the same steps replace the whole table instead, for
data with no partition value. The table must not be partitioned, and its schema
is replaced with the load's.

### Deleting old loads of a partition

`prune_partition_loads` follows the same rules as `prune_parquet_loads`. It finds
the published load from the `load_id` values stored in the partition (or the
whole table, for `partition_value=None`):

```python
from gbq_connector import prune_partition_loads

prune_partition_loads(
    "my-bucket", "overgrad/students/grad_year=2027", "my-project.overgrad.students", 2027,
    keep=3,                        # the published load + the 2 loads before it
    protect_load_ids=[previous],   # never delete the rollback target
    dry_run=True,
)
```

It raises `PruneError` and deletes nothing if the table or partition is missing,
the published load has no folder under `prefix_root`, or the published load
changes while it runs.

## Tests

```bash
pip install -e ".[testing]"
pytest
```
