from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from io import StringIO
from os import getenv
from typing import Union

from google import auth
from google.api_core.exceptions import NotFound
from google.cloud import storage
import pandas as pd

from gbq_connector.utils.exceptions import CloudFileNotFoundError


class CloudStorageClient:

    def __init__(self, project: Union[str, None] = None):
        self._project = project or getenv("GBQ_PROJECT")
        self._storage_client = self._build_storage_client()

    @staticmethod
    def _build_storage_client():
        credentials, project = auth.default(
            scopes=[
                "https://www.googleapis.com/auth/cloud-platform"
            ]
        )

        return storage.Client(credentials=credentials, project=project)

    @property
    def project(self) -> str:
        return self._project

    @project.setter
    def project(self, project: str) -> None:
        self._project = project

    def load_file_to_cloud(self, bucket: str, blob: str, local_file_path: str):
        """Loads file of any type to Google Cloud Storage"""
        bucket = self._storage_client.bucket(bucket)
        blob: storage.Blob = bucket.blob(blob)
        blob.upload_from_file(local_file_path)

    def load_in_memory_file_to_cloud(self, bucket: str, blob: str, file_object: BytesIO):
        """Loads in-memory byte file to Google Cloud Storage"""
        bucket = self._storage_client.bucket(bucket)
        blob: storage.Blob = bucket.blob(blob)
        blob.upload_from_file(file_object, rewind=True)

    def load_dataframe_to_cloud_as_csv(self, bucket: str, blob: str, df: pd.DataFrame):
        """Ingests Pandas Dataframe and loads to Google Cloud Storage as csv file"""
        csv_buffer = StringIO()
        df.to_csv(csv_buffer, index=False)
        csv_buffer.seek(0)

        bucket = self._storage_client.bucket(bucket)
        blob: storage.Blob = bucket.blob(blob)
        blob.upload_from_string(csv_buffer.getvalue(), content_type="text/csv")

    def load_dataframe_to_cloud_as_parquet(
        self,
        bucket: str,
        blob: str,
        df: pd.DataFrame,
        as_strings: bool = False,
    ) -> None:
        """
        Ingests Pandas Dataframe and loads to Google Cloud Storage as a Parquet file.

        If as_strings is True, every column is cast to string before writing, so
        the Parquet schema is all strings. Null values stay null rather than
        becoming the text "nan" or "None".
        """
        if as_strings:
            df = df.astype("string")

        parquet_buffer = BytesIO()
        df.to_parquet(parquet_buffer, index=False, engine="pyarrow")
        parquet_buffer.seek(0)

        bucket = self._storage_client.bucket(bucket)
        blob: storage.Blob = bucket.blob(blob)
        blob.upload_from_file(parquet_buffer, content_type="application/vnd.apache.parquet")

    def delete_file(self, bucket: str, blob: str) -> None:
        """Deletes a file from a bucket in cloud storage"""
        bucket = self._storage_client.bucket(bucket)
        blob = bucket.blob(blob)

        try:
            blob.delete()
        except NotFound:
            raise CloudFileNotFoundError(f"File '{blob.name}' not found in bucket '{bucket.name}'.")

    def delete_folder(self, bucket: str, folder_prefix: str) -> None:
        bucket = self._storage_client.bucket(bucket)

        # List all objects with the given prefix
        blobs = bucket.list_blobs(prefix=folder_prefix)

        # Delete each blob
        for blob in blobs:
            try:
                blob.delete()
            except NotFound:
                raise CloudFileNotFoundError(f"File '{blob.name}' not found in bucket '{bucket.name}'.")

    def copy_folder(
        self,
        source_bucket: str,
        source_prefix: str,
        destination_prefix: str,
        destination_bucket: Union[str, None] = None,
        overwrite: bool = True,
        move: bool = False,
        max_workers: int = 1,
    ) -> list[str]:
        """
        Copies every object under a folder prefix in Google Cloud Storage to another folder.

        Subfolders and folder placeholder objects are copied with the same structure.
        If destination_bucket is not given, the copy stays in the source bucket.

        If overwrite is False, files that already exist at the destination are skipped.
        If move is True, each source file is deleted after it is copied. Skipped files
        are not deleted. If max_workers is greater than 1, files are copied in parallel
        using that many threads.

        Returns the destination names of the files that were copied.
        """
        if max_workers < 1:
            raise ValueError("max_workers must be at least 1.")

        source_prefix = self._normalize_folder_prefix(source_prefix)
        destination_prefix = self._normalize_folder_prefix(destination_prefix)
        destination_bucket = destination_bucket or source_bucket

        if source_bucket == destination_bucket and (
            source_prefix.startswith(destination_prefix) or destination_prefix.startswith(source_prefix)
        ):
            raise ValueError(
                f"Source folder '{source_prefix}' and destination folder '{destination_prefix}' "
                f"overlap in bucket '{source_bucket}'."
            )

        src_bucket = self._storage_client.bucket(source_bucket)
        dst_bucket = self._storage_client.bucket(destination_bucket)

        # Store the listing before copying so new objects are never picked up mid-copy
        source_blobs = list(src_bucket.list_blobs(prefix=source_prefix))
        if not source_blobs:
            raise CloudFileNotFoundError(
                f"No files found under '{source_prefix}' in bucket '{source_bucket}'."
            )

        existing_names = set()
        if not overwrite:
            existing_names = {blob.name for blob in dst_bucket.list_blobs(prefix=destination_prefix)}

        to_copy = []
        for source_blob in source_blobs:
            new_name = destination_prefix + source_blob.name[len(source_prefix):]
            if new_name not in existing_names:
                to_copy.append((source_blob, new_name))

        def copy_one(item: tuple) -> str:
            source_blob, new_name = item
            destination_blob = dst_bucket.blob(new_name)

            # rewrite works for objects of any size and across locations and storage classes
            token, _, _ = destination_blob.rewrite(source_blob)
            while token is not None:
                token, _, _ = destination_blob.rewrite(source_blob, token=token)

            if move:
                try:
                    source_blob.delete()
                except NotFound:
                    raise CloudFileNotFoundError(
                        f"File '{source_blob.name}' not found in bucket '{source_bucket}'."
                    )
            return new_name

        if max_workers == 1:
            return [copy_one(item) for item in to_copy]

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            return list(executor.map(copy_one, to_copy))

    @staticmethod
    def _normalize_folder_prefix(prefix: str) -> str:
        """Adds a trailing slash to a folder prefix. An empty prefix means the bucket root."""
        if prefix and not prefix.endswith("/"):
            return prefix + "/"
        return prefix

    def list_blobs(self, bucket: str, folder_prefix: str, file_extension: Union[None, str] = None) -> Iterable:
        """List all blobs in a folder in Google Cloud Storage, optionally filtering by file extension"""
        bucket = self._storage_client.bucket(bucket)
        blobs = bucket.list_blobs(prefix=folder_prefix)
        for blob in blobs:
            # Skip folder placeholder objects
            if blob.name.endswith("/"):
                continue
            if file_extension and not blob.name.lower().endswith(file_extension.lower()):
                continue
            yield blob


    def get_csv_blob_as_dataframe(self, bucket: str, blob_name: str) -> pd.DataFrame:
        """
        Fetch a specific CSV blob from GCS and return it as a pandas DataFrame.
        """
        bucket = self._storage_client.bucket(bucket)
        blob = bucket.blob(blob_name)

        if not blob.exists():
            raise FileNotFoundError(f"Blob not found: gs://{bucket}/{blob_name}")

        data = blob.download_as_bytes()
        df = pd.read_csv(BytesIO(data))

        return df
