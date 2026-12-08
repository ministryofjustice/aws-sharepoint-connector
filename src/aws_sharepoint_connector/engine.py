"""Engine module for handling file transfers between S3 and SharePoint."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import boto3

from aws_sharepoint_connector.config import (
    S3Bucket,
    SecretConfig,
    SharePointLibrary,
)
from aws_sharepoint_connector.exceptions import (
    IncorrectObjectTypeError,
    NoArchiveFolderGivenError,
    ObjectNotFoundError,
    ProcessingError,
)
from aws_sharepoint_connector.output_models import FileObject
from aws_sharepoint_connector.s3 import S3Connector
from aws_sharepoint_connector.sharepoint import SharePointConnector
from aws_sharepoint_connector.utils import (
    normalise_extension,
    setup_logger,
    validate_path,
)

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

log = setup_logger()


@dataclass(frozen=True, slots=True)
class Result:
    """Class to represent the result of a file transfer operation.

    Attributes:
        source (str): The source file path (S3 key or SharePoint path).
        destination (str): The destination file path (SharePoint path or S3 key).
        content_size (int): The size of the transferred content in bytes.
        source_handling (Literal["archive", "delete", "none"]): How the source file
            was handled after transfer.
        status (str): 'success' when the transfer workflow completes, or 'skipped'
            when the source is empty and no upload or source handling is performed.
        target_url (str): URL of the uploaded file (SharePoint ``webUrl`` or
            ``s3://`` URI), empty if not populated (e.g. skipped transfers).

    """

    source: str
    destination: str
    content_size: int
    source_handling: Literal["archive", "delete", "none"]
    status: str
    target_url: str = ""


@dataclass
class Engine(ABC):
    """Abstract base class for different storage engines.

    This class provides a common interface for engines that handle file transfers
    between S3 and SharePoint. Subclasses must implement methods for listing,
    downloading, uploading, and deleting files, as well as validating transfer plans.

    Methods:
        _list_source_files: List files available in the source storage.
        list_source_files: Public method to list files available in the source storage.
        _download_file: Download a file from the source storage.
        _upload_file: Upload a file to the destination storage.
        _delete_source_file: Delete file from S3 after successful transfer.
        _archive_source_file: Archive file in the S3 after successful transfer.
        _validate_plan: Validate planned file movement is feasible before execution.
        _copy: Transfer a single file from source to destination storage.
        copy: Public method to transfer a single file from source to destination.

    """

    secrets: SecretConfig
    library: SharePointLibrary
    bucket: S3Bucket
    sharepoint_connector: SharePointConnector = field(init=False)
    s3_connector: S3Connector = field(init=False)
    s3_client: S3Client = field(init=False, repr=False)

    def __post_init__(self) -> None:
        """Post-initialization to create S3 and SharePoint connectors."""
        log.info(
            "Initialising engine '%s' for SharePoint library '%s' and S3 bucket '%s'.",
            self.__class__.__name__,
            self.library.library,
            self.bucket.bucket,
        )
        self.s3_client = boto3.client("s3")
        self.sharepoint_connector = SharePointConnector(
            secrets=self.secrets, library=self.library
        )
        self.s3_connector = S3Connector(
            client=self.s3_client, bucket=self.bucket.bucket
        )

    @abstractmethod
    def _list_source_files(
        self,
        folders: list[str],
        include_ext: list[str],
        exclude_ext: list[str],
    ) -> list[FileObject]:
        """List files available in the source storage."""

    def list_source_files(
        self,
        search_folders: list[str] | None = None,
        include_ext: list[str] | None = None,
        exclude_ext: list[str] | None = None,
    ) -> list[FileObject]:
        """List source files in the active source storage.

        Args:
            search_folders (list[str] | None): Optional folders/prefixes to filter
                results (e.g. ``["reports/2026/"]``). Defaults to ``None``
                (list all source files).
            include_ext (list[str] | None): Optional list of file extensions to include
                (e.g. ``[".csv", ".json"]``).
            exclude_ext (list[str] | None): Optional list of file extensions to exclude
                (e.g. ``[".tmp", ".bak"]``).

        Returns:
            list[FileObject]: Matching source files with names, paths relative to
                the bucket/library root, and creation and last-modified timestamps.

        Raises:
            ProcessingError: If the listing request fails.

        """
        folders = (
            [folder.strip("/") for folder in search_folders] if search_folders else []
        )
        include_ext = (
            [normalise_extension(ext) for ext in include_ext] if include_ext else []
        )
        exclude_ext = (
            [normalise_extension(ext) for ext in exclude_ext] if exclude_ext else []
        )

        return self._list_source_files(
            folders=folders, include_ext=include_ext, exclude_ext=exclude_ext
        )

    @abstractmethod
    def _download_file(self, source: str) -> bytes:
        """Download a file from the source storage."""

    @abstractmethod
    def _upload_file(self, content: bytes, destination: str, content_size: int) -> str:
        """Upload a file to the destination storage.

        Returns:
            str: URL of the uploaded file (SharePoint ``webUrl`` or ``s3://`` URI).

        """

    @abstractmethod
    def _archive_source_file(
        self, source: str, archive_folder: str, content_size: int
    ) -> None:
        """Archive a file in the source storage after successful transfer."""

    @abstractmethod
    def _delete_source_file(self, source: str) -> None:
        """Delete a file from the source storage after successful transfer."""

    @abstractmethod
    def _validate_plan(self, source: str, destination: str) -> None:
        """Validate planned file movement is feasible before execution."""

    def _copy(
        self,
        source: str,
        destination: str,
        archive_folder: str = "",
        *,
        source_handling: Literal["archive", "delete", "none"] = "none",
    ) -> Result:
        """Transfer a single file from source to destination storage."""
        self._validate_plan(source=source, destination=destination)
        content = self._download_file(source)

        content_size = len(content)

        if not content_size:
            log.info(
                "Downloaded source file '%s' is empty (0 bytes). "
                "Skipping upload to destination '%s'.",
                source,
                destination,
            )
            return Result(
                source=source,
                destination=destination,
                content_size=content_size,
                source_handling=source_handling,
                status="skipped",
            )

        target_url = self._upload_file(content, destination, content_size)
        log.info(
            "Transfer workflow complete: '%s' -> '%s' (%s bytes transferred)",
            source,
            destination,
            content_size,
        )
        if source_handling == "delete":
            self._delete_source_file(source)
        if source_handling == "archive":
            self._archive_source_file(source, archive_folder, content_size)

        return Result(
            source=source,
            destination=destination,
            content_size=content_size,
            source_handling=source_handling,
            status="success",
            target_url=target_url,
        )

    def copy(
        self,
        source: str,
        destination: str,
        archive_folder: str = "",
        *,
        source_handling: Literal["archive", "delete", "none"] = "none",
    ) -> Result:
        """Transfer a single file from source to destination storage.

        Args:
            source (str): Source file path (S3 key or SharePoint path).
            destination (str): Destination file path (SharePoint path or S3 key).
            archive_folder (str): The SharePoint folder or S3 directory to move the
                source file to if source_handling is 'archive'. This must be a directory
                path, not a file path (i.e., in the same format as the source, without
                the file name and extension). It must be in the same s3 bucket or
                SharePoint library as the source file.
            source_handling (Literal["archive", "delete", "none"]): How to handle the
                 source file after a successful transfer.

        Returns:
            Result: An object containing details of the transfer operation.

        Raises:
            ProcessingError: If any step of the transfer fails, including validation,
                download, upload, source deletion, or source archiving.
            ObjectNotFoundError: If the source file does not exist in source storage.
            InvalidPathError: If ``source``, ``destination``, or ``archive_folder`` is
                empty, absolute, or contains unsafe ``..`` traversal segments.

        Source is the full S3 key (excluding the bucket name) or the full path to the
        SharePoint file (excluding the site and library). Destination is the full path
        to the SharePoint file (excluding the site and library) or the full S3 key
        (excluding the bucket name).

        Setting source handling to 'delete' will remove the source file after a
        successful upload and verification.
        Setting to 'archive' will archive the source file after a successful upload
        and verification.

        """
        validate_path(source, "source")
        validate_path(destination, "destination")
        validate_path(archive_folder, "archive_folder", allow_empty=True)

        if source_handling == "archive" and not archive_folder:
            err = "archive_folder must be provided when source_handling is 'archive'."
            raise NoArchiveFolderGivenError(err)

        log.info(
            "Starting transfer workflow: '%s' -> '%s' (source_handling=%s)",
            source,
            destination,
            source_handling,
        )

        return self._copy(
            source=source,
            destination=destination,
            archive_folder=archive_folder,
            source_handling=source_handling,
        )


class UploadToSharePointEngine(Engine):
    """Engine for uploading files from S3 to SharePoint.

    Methods:
        _list_source_files: List files available in the S3 source bucket.
        _download_file: Download a file from the S3 source bucket.
        _upload_file: Upload a file to the SharePoint destination.
        _delete_source_file: Delete file from S3 after successful transfer.
        _archive_source_file: Archive file in the S3 after successful transfer.
        _validate_plan: Validate planned file movement is feasible before execution.
        _copy: Transfer a single file from S3 to SharePoint.
        copy: Public method to transfer a single file from S3 to SharePoint.

    """

    def _list_source_files(
        self,
        folders: list[str],
        include_ext: list[str],
        exclude_ext: list[str],
    ) -> list[FileObject]:
        """List all source file objects in the S3 source bucket.

        Args:
            folders (list[str] | None): Optional key/prefix filters
                (e.g. ``["reports/2026/"]``). Defaults to ``None``
                (list all source files).
            include_ext (list[str] | None): Optional list of file extensions to include
                (e.g. ``[".csv", ".json"]``).
            exclude_ext (list[str] | None): Optional list of file extensions to exclude
                (e.g. ``[".tmp", ".bak"]``).

        Returns:
            list[FileObject]: Matching S3 objects with names, keys, and timestamps.
                Both timestamps use S3's last-modified time.

        Raises:
            ProcessingError: If the listing request fails.

        """
        return self.s3_connector.list_objects(
            prefixes=folders, include_ext=include_ext, exclude_ext=exclude_ext
        )

    def _validate_plan(self, source: str, destination: str) -> None:
        """Validate planned file movement is feasible before execution.

        Validates that:

        - The S3 source bucket is accessible.
        - The source S3 key exists.
                - The destination SharePoint parent folder is valid and can be used.
                    Missing folders are created automatically.

        Args:
            source (str): Source file path (S3 key).
            destination (str): Destination file path (SharePoint path).

        Raises:
            ProcessingError: If one or more validation checks fail.

        """
        log.info(
            "Validating S3->SharePoint transfer for source '%s' and destination '%s'.",
            source,
            destination,
        )
        errors: list[str] = []

        try:
            self.s3_connector.check_bucket_exists()
        except ProcessingError as exc:
            errors.append(str(exc))

        try:
            self.s3_connector.set_key(source)
            self.s3_connector.check_object_exists()
        except ProcessingError as exc:
            errors.append(str(exc))

        folder = str(Path(destination).parent)
        folder_exists = False
        if folder and folder != ".":
            try:
                self.sharepoint_connector.check_object_exists(folder, "folder")
                folder_exists = True
            except ObjectNotFoundError:
                log.info(
                    "SharePoint destination folder '%s' does not exist yet and "
                    "will be created during upload.",
                    folder,
                )
                folder_exists = False
            except (
                IncorrectObjectTypeError,
                ProcessingError,
            ) as exc:
                errors.append(str(exc))

        if errors:
            all_errors = "\n".join(f"  - {e}" for e in errors)
            err = f"Validation failed with {len(errors)} error(s):\n {all_errors}"
            raise ProcessingError(err)

        if not folder_exists:
            self.sharepoint_connector.create_missing_folders(folder_path=folder)

        log.info("Validation complete for S3->SharePoint transfer plan.")

    def _download_file(self, source: str) -> bytes:
        """Download a file from S3 and return its content as bytes.

        Args:
            source (str): The source S3 key.

        Returns:
            bytes: The content of the S3 object as bytes.

        Raises:
            ProcessingError: If the S3 download fails.

        """
        log.info("Downloading s3://%s/%s...", self.bucket.bucket, source)
        self.s3_connector.set_key(source)
        return self.s3_connector.download_from_s3()

    def _upload_file(self, content: bytes, destination: str, content_size: int) -> str:
        """Upload a file to SharePoint.

        Args:
            content (bytes): The content of the file to upload as bytes.
            destination (str): The destination path in SharePoint.
            content_size (int): The size of the content in bytes.

        Returns:
            str: Browser-facing SharePoint URL of the uploaded file.

        Raises:
            FileSizeMismatchError: If the uploaded file does not match expected size.
            ObjectNotFoundError: If the destination folder does not exist in SharePoint.
            ProcessingError: If the SharePoint upload or verification fails.

        """
        log.info(
            "Uploading %s bytes to SharePoint destination '%s'.",
            content_size,
            destination,
        )
        self.sharepoint_connector.update_with_file_path(destination)
        self.sharepoint_connector.set_upload_url()
        self.sharepoint_connector.upload_stream_in_chunks(
            BytesIO(content), content_size
        )
        return self.sharepoint_connector.verify_uploaded_file(
            content_size,
            "destination",
        )

    def _archive_source_file(
        self, source: str, archive_folder: str, content_size: int
    ) -> None:
        """Archive a file in S3.

        Args:
            source (str): The source S3 key.
            archive_folder (str): The S3 key to move the source file to.
                This must be a folder path, not a file path (i.e., in the same format
                as the source, without the file name and extension).
            content_size (int): The size of the content in bytes.

        Raises:
            NoArchiveFolderGivenError: If archive_folder is not provided when
                source_handling is 'archive'.
            ProcessingError: If the S3 archiving fails.

        """
        archive_key = str(Path(archive_folder) / Path(source).name)
        log.info(
            "Archiving transferred source object from S3: s3://%s/%s -> s3://%s/%s",
            self.bucket.bucket,
            source,
            self.bucket.bucket,
            archive_key,
        )
        self.s3_connector.set_archive_key(archive_key)
        self.s3_connector.archive_object(content_size)

    def _delete_source_file(self, source: str) -> None:
        """Delete a file from S3.

        Args:
            source (str): The source S3 key.

        Returns:
            None

        Raises:
            ProcessingError: If the S3 deletion fails.

        """
        log.info(
            "Deleting transferred source object from S3: s3://%s/%s",
            self.bucket.bucket,
            source,
        )
        self.s3_connector.set_key(source)
        self.s3_connector.delete_object()


class UploadToS3Engine(Engine):
    """Engine for uploading files from SharePoint to S3.

    Methods:
        list_source_files: List files available in the SharePoint library.
        _download_file: Download a file from the SharePoint library.
        _upload_file: Upload a file to the S3 destination.
        _delete_source_file: Delete file from SharePoint after successful transfer.
        _archive_source_file: Archive file in SharePoint after successful transfer.
        _validate_plan: Validate planned file movement is feasible before execution.
        _copy: Transfer a single file from SharePoint to S3.
        copy: Public method to transfer a single file from SharePoint to S3.

    """

    def _list_source_files(
        self,
        folders: list[str] | None = None,
        include_ext: list[str] | None = None,
        exclude_ext: list[str] | None = None,
    ) -> list[FileObject]:
        """List all file objects in the SharePoint source library.

        Args:
            folders (list[str] | None): Optional list of folders to search within
                (e.g. ``["reports/2026/"]``). Defaults to ``None`` (search all folders).
            include_ext (list[str] | None): Optional list of file extensions to include
                (e.g. ``[".csv", ".json"]``).
            exclude_ext (list[str] | None): Optional list of file extensions to exclude
                (e.g. ``[".tmp", ".bak"]``).

        Returns:
            list[FileObject]: Matching SharePoint files with names, paths relative
                to the library root, and creation and last-modified timestamps.

        Raises:
            ProcessingError: If the listing request fails.

        """
        return self.sharepoint_connector.list_files(
            folders=folders, include_ext=include_ext, exclude_ext=exclude_ext
        )

    def _validate_plan(self, source: str, destination: str) -> None:
        """Validate planned file movement is feasible before execution.

        Validates that:

        - The S3 destination bucket is accessible.
        - The source file exists in SharePoint.

        All errors are collected before raising, so the caller receives a single
        report of every problem.

        Args:
            source (str): Source file path (SharePoint path).
            destination (str): Destination file path (S3 key).

        Raises:
            ProcessingError: If one or more validation checks fail.

        """
        log.info(
            "Validating SharePoint->S3 transfer for source '%s' and destination '%s'.",
            source,
            destination,
        )
        errors: list[str] = []

        try:
            self.s3_connector.check_bucket_exists()
        except ProcessingError as exc:
            errors.append(str(exc))

        try:
            self.sharepoint_connector.check_object_exists(source, "file")
        except (IncorrectObjectTypeError, ObjectNotFoundError, ProcessingError) as exc:
            errors.append(str(exc))

        if errors:
            all_errors = "\n".join(f"  - {e}" for e in errors)
            err = f"Validation failed with {len(errors)} error(s):\n {all_errors}"
            raise ProcessingError(err)

        log.info("Validation complete for SharePoint->S3 transfer plan.")

    def _download_file(self, source: str) -> bytes:
        """Download a file from SharePoint and return its content as bytes.

        Args:
            source (str): The source path in SharePoint.

        Returns:
            bytes: The content of the SharePoint file as bytes.

        Raises:
            ProcessingError: If the SharePoint download fails.

        """
        log.info(
            "Downloading '%s' from SharePoint library '%s'...",
            source,
            self.library.library,
        )
        self.sharepoint_connector.update_with_file_path(source)
        self.sharepoint_connector.set_download_url()
        return self.sharepoint_connector.fetch_file()

    def _upload_file(self, content: bytes, destination: str, content_size: int) -> str:
        """Upload a file to S3 and verify the uploaded object.

        Args:
            content (bytes): The content of the file to upload as bytes.
            destination (str): The destination S3 key.
            content_size (int): The size of the content in bytes.

        Returns:
            str: The ``s3://`` URI of the uploaded object.

        Raises:
            ProcessingError: If the S3 upload or verification fails.

        """
        log.info(
            "Uploading %s bytes to S3 destination s3://%s/%s.",
            content_size,
            self.bucket.bucket,
            destination,
        )
        self.s3_connector.set_key(destination)
        self.s3_connector.upload_to_s3(content)
        self.s3_connector.verify_uploaded_object(content_size, "destination")
        return f"s3://{self.bucket.bucket}/{destination}"

    def _archive_source_file(
        self, source: str, archive_folder: str, content_size: int
    ) -> None:
        """Archive a file in SharePoint.

        Args:
            source (str): The source SharePoint file path.
            archive_folder (str): The SharePoint folder to move the source file to.
                This must be a folder path, not a file path (i.e., in the same format
                as the source, without the file name and extension).
            content_size (int): The size of the content in bytes.

        Raises:
            NoArchiveFolderGivenError: If archive_folder is not provided when
                source_handling is 'archive'.
            ProcessingError: If the SharePoint archiving fails.

        """
        archive_path = str(Path(archive_folder) / Path(source).name)
        log.info(
            "Archiving transferred source object in SharePoint: '%s' -> '%s'",
            source,
            archive_path,
        )
        self.sharepoint_connector.set_archive_url(archive_folder)
        self.sharepoint_connector.archive_file(content_size)

    def _delete_source_file(self, source: str) -> None:
        """Delete a file from SharePoint.

        Args:
            source (str): The source SharePoint file path.

        Returns:
            None

        Raises:
            ProcessingError: If the SharePoint deletion fails.

        """
        log.info("Deleting transferred source file from SharePoint: '%s'", source)
        self.sharepoint_connector.update_with_file_path(source)
        self.sharepoint_connector.delete_file()
