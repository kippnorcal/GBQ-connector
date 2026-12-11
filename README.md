# GBQ-connector

A simple package to abstract common tasks in GOogle Big Query, Google Cloud Storage, and dbt.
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

## Tests

```bash
pip install -e ".[testing]"
pytest
```
