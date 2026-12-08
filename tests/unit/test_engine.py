"""Unit tests for the engine module."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from aws_sharepoint_connector import engine
from aws_sharepoint_connector.config import SecretConfig
from aws_sharepoint_connector.exceptions import (
    NoArchiveFolderGivenError,
    ObjectNotFoundError,
    ProcessingError,
)
from aws_sharepoint_connector.output_models import FileObject
from aws_sharepoint_connector.s3 import S3Connector
from aws_sharepoint_connector.sharepoint import SharePointConnector
from tests import test_utils as utils

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

SP_FILE_PATH = utils.SP_FILE_PATH
SP_FILE_NAME = utils.SP_FILE_NAME
S3_KEY = utils.S3_KEY
S3_BUCKET_NAME = utils.S3_BUCKET
DEST_S3_BUCKET = "my-destination-bucket"
FAKE_URL = "https://fake.sharepoint.com/sites/fake/file.csv"


def test_result_stores_transfer_details() -> None:
    """Result stores all transfer metadata provided at construction."""
    result = engine.Result(
        source="reports/2026/file.csv",
        destination="archive/reports/2026/file.csv",
        content_size=123,
        source_handling="archive",
        status="success",
        target_url="https://contoso.sharepoint.com/sites/fake/file.csv",
    )

    assert result.source == "reports/2026/file.csv"
    assert result.destination == "archive/reports/2026/file.csv"
    assert result.content_size == 123
    assert result.source_handling == "archive"
    assert result.status == "success"
    assert result.target_url == "https://contoso.sharepoint.com/sites/fake/file.csv"


def test_result_defaults_target_url_to_empty_string() -> None:
    """Result defaults target_url to an empty string when not provided."""
    result = engine.Result(
        source="reports/2026/file.csv",
        destination="path/to/file.csv",
        content_size=123,
        source_handling="none",
        status="success",
    )

    assert result.target_url == ""


def test_result_is_immutable() -> None:
    """Result is immutable so transfer metadata cannot be mutated post-copy."""
    result = engine.Result(
        source="source.csv",
        destination="destination.csv",
        content_size=42,
        source_handling="none",
        status="success",
    )

    with pytest.raises(FrozenInstanceError):
        result.status = "failure"  # type: ignore[misc]


class TestEngines:
    """Unit tests for the UploadToSharePointEngine and UploadToS3Engine classes."""

    def setup_engine(
        self, engine_to_use: str, s3: S3Client
    ) -> engine.UploadToSharePointEngine | engine.UploadToS3Engine:
        """Set up the engine for testing."""
        if engine_to_use == "sharepoint":
            with utils.sharepoint_connector_patches():
                return engine.UploadToSharePointEngine(
                    secrets=SecretConfig(),  # type: ignore[call-arg]
                    library=utils.make_sharepoint_library(),
                    bucket=utils.make_s3_bucket(),
                )
        if engine_to_use == "s3":
            with utils.sharepoint_connector_patches():
                return engine.UploadToS3Engine(
                    secrets=SecretConfig(),  # type: ignore[call-arg]
                    library=utils.make_sharepoint_library(),
                    bucket=utils.make_s3_bucket(),
                )
        err = "Invalid engine type specified: expected 'sharepoint' or 's3'"
        raise ValueError(err)

    def test_upload_sharepoint_list_source_files(self, s3: S3Client) -> None:
        """list_source_files returns all S3 object keys from the source bucket."""
        with patch.object(
            S3Connector,
            "list_objects",
            return_value=[
                FileObject(
                    path="file1.csv",
                    name="file1.csv",
                    created_datetime=None,
                    last_modified_datetime=None,
                ),
                FileObject(
                    path="file2.csv",
                    name="file2.csv",
                    created_datetime=None,
                    last_modified_datetime=None,
                ),
            ],
        ) as mock_list:
            upload_sp_engine = self.setup_engine("sharepoint", s3)
            files = upload_sp_engine.list_source_files(
                ["/folder/", "other/folder/", "another/folder"],
                [".CSV", "csv"],
                [".XlSx"],
            )

        assert [file.path for file in files] == ["file1.csv", "file2.csv"]

        mock_list.assert_called_once_with(
            prefixes=["folder", "other/folder", "another/folder"],
            include_ext=["csv", "csv"],
            exclude_ext=["xlsx"],
        )

    @pytest.mark.parametrize(
        ("source", "destination"),
        [
            ("reports/2026/file.csv", "path/to/file.csv"),
            ("file2.csv", "file2.csv"),
        ],
    )
    def test_upload_sharepoint_validate_plan_valid(
        self, source: str, destination: str, s3: S3Client
    ) -> None:
        """Test that validate_plan does not error on valid plans."""
        upload_sp_engine = self.setup_engine("sharepoint", s3)

        with (
            patch.object(S3Connector, "check_bucket_exists"),
            patch.object(S3Connector, "set_key"),
            patch.object(S3Connector, "check_object_exists"),
            patch.object(SharePointConnector, "check_object_exists"),
        ):
            upload_sp_engine._validate_plan(source, destination)
        assert True  #  No exceptions raised

    @pytest.mark.parametrize(
        ("object_to_fail", "method_to_fail"),
        [
            (S3Connector, "check_bucket_exists"),
            (S3Connector, "set_key"),
            (S3Connector, "check_object_exists"),
            (SharePointConnector, "check_object_exists"),
        ],
    )
    def test_upload_sharepoint_validate_plan_invalid(
        self,
        object_to_fail: type[SharePointConnector | S3Connector],
        method_to_fail: str,
        s3: S3Client,
    ) -> None:
        """Test that validate_plan raises ProcessingError for an invalid plan."""
        upload_sp_engine = self.setup_engine("sharepoint", s3)

        with (
            patch.object(S3Connector, "check_bucket_exists"),
            patch.object(S3Connector, "set_key"),
            patch.object(S3Connector, "check_object_exists"),
            patch.object(SharePointConnector, "check_object_exists"),
            patch.object(
                object_to_fail,
                method_to_fail,
                side_effect=ProcessingError("Validation failed"),
            ),
            pytest.raises(ProcessingError) as exc_info,
        ):
            upload_sp_engine._validate_plan(
                source="reports/2026/file.csv",
                destination="path/to/file.csv",
            )

        assert "Validation failed" in str(exc_info.value)
        assert "Validation failed with 1 error(s)" in str(exc_info.value)

    def test_upload_sharepoint_validation_plan_multi_invalid(
        self, s3: S3Client
    ) -> None:
        """Test that validate_plan raises ProcessingError for multiple issues."""
        upload_sp_engine = self.setup_engine("sharepoint", s3)

        with (
            patch.object(
                S3Connector,
                "check_bucket_exists",
                side_effect=ProcessingError("S3 validation failed"),
            ),
            patch.object(
                SharePointConnector,
                "check_object_exists",
                side_effect=ProcessingError("SharePoint validation failed"),
            ),
            patch.object(S3Connector, "set_key"),
            patch.object(S3Connector, "check_object_exists"),
            pytest.raises(ProcessingError) as exc_info,
        ):
            upload_sp_engine._validate_plan(
                source="reports/2026/file.csv", destination="path/to/file.csv"
            )

        assert "S3 validation failed" in str(exc_info.value)
        assert "SharePoint validation failed" in str(exc_info.value)
        assert "Validation failed with 2 error(s)" in str(exc_info.value)

    def test_upload_sharepoint_download_file(self, s3: S3Client) -> None:
        """Test that download_file fetches the correct bytes from S3."""
        with (
            patch.object(
                S3Connector, "download_from_s3", return_value=b"file content"
            ) as mock_download,
            patch.object(S3Connector, "set_key") as mock_update_key,
        ):
            upload_sp_engine = self.setup_engine("sharepoint", s3)
            data = upload_sp_engine._download_file(S3_KEY)

        assert data == b"file content"
        mock_update_key.assert_called_once_with(S3_KEY)
        mock_download.assert_called_once_with()

    def test_upload_sharepoint_upload_file(self, s3: S3Client) -> None:
        """Test that upload_file calls the correct SharePoint methods."""
        with (
            patch.object(
                SharePointConnector, "update_with_file_path"
            ) as mock_update_path,
            patch.object(SharePointConnector, "set_upload_url") as mock_set_upload_url,
            patch.object(
                SharePointConnector, "upload_stream_in_chunks"
            ) as mock_upload_stream,
            patch.object(
                SharePointConnector,
                "verify_uploaded_file",
                return_value=FAKE_URL,
            ) as mock_verify_upload,
        ):
            upload_sp_engine = self.setup_engine("sharepoint", s3)
            target_url = upload_sp_engine._upload_file(
                b"Test content", SP_FILE_PATH, len(b"Test content")
            )

        mock_update_path.assert_called_once_with(SP_FILE_PATH)
        mock_set_upload_url.assert_called_once_with()
        assert mock_upload_stream.call_count == 1
        assert mock_upload_stream.call_args[0][0].getvalue() == b"Test content"
        assert mock_upload_stream.call_args[0][1] == len(b"Test content")
        mock_verify_upload.assert_called_once_with(len(b"Test content"), "destination")
        assert target_url == FAKE_URL

    def test_upload_sharepoint_validate_plan_allows_missing_destination_folder(
        self, s3: S3Client
    ) -> None:
        """validate_plan allows missing SharePoint folders that will be auto-created."""
        upload_sp_engine = self.setup_engine("sharepoint", s3)

        with (
            patch.object(S3Connector, "check_bucket_exists"),
            patch.object(S3Connector, "set_key"),
            patch.object(S3Connector, "check_object_exists"),
            patch.object(
                SharePointConnector,
                "check_object_exists",
                side_effect=ObjectNotFoundError("Folder not found in SharePoint"),
            ),
            patch.object(SharePointConnector, "create_missing_folders"),
        ):
            upload_sp_engine._validate_plan(
                source="reports/2026/file.csv", destination="path/to/file.csv"
            )

    def test_upload_sharepoint_delete_source_file(self, s3: S3Client) -> None:
        """Test that delete_source_file calls the correct S3 method."""
        with (
            patch.object(S3Connector, "set_key") as mock_update_key,
            patch.object(S3Connector, "delete_object") as mock_delete_object,
        ):
            upload_sp_engine = self.setup_engine("sharepoint", s3)
            upload_sp_engine._delete_source_file(S3_KEY)

        mock_update_key.assert_called_once_with(S3_KEY)
        mock_delete_object.assert_called_once_with()

    def test_upload_sharepoint_archive_source_file(self, s3: S3Client) -> None:
        """archive_source_file sets archive key and archives source object in S3."""
        archive_folder = "archive/reports/2026"

        with (
            patch.object(S3Connector, "set_archive_key") as mock_set_archive_key,
            patch.object(S3Connector, "archive_object") as mock_archive_object,
        ):
            upload_sp_engine = self.setup_engine("sharepoint", s3)
            upload_sp_engine._archive_source_file(S3_KEY, archive_folder, 123)

        mock_set_archive_key.assert_called_once_with("archive/reports/2026/file1.csv")
        mock_archive_object.assert_called_once_with(123)

    def test_upload_sharepoint_copy_empty_file(self, s3: S3Client) -> None:
        """Copy calls archive_source_file when source_handling is archive."""
        with (
            patch.object(
                engine.UploadToSharePointEngine,
                "_download_file",
                return_value=b"",
            ) as mock_download,
            patch.object(
                engine.UploadToSharePointEngine, "_validate_plan"
            ) as mock_validate,
        ):
            upload_sp_engine = self.setup_engine("sharepoint", s3)
            result = upload_sp_engine.copy(
                source="reports/2026/file.csv",
                destination="path/to/file.csv",
                archive_folder="archive/path",
                source_handling="archive",
            )

        assert result.source == "reports/2026/file.csv"
        assert result.destination == "path/to/file.csv"
        assert result.content_size == 0
        assert result.source_handling == "archive"
        assert result.status == "skipped"
        assert result.target_url == ""
        mock_download.assert_called_once_with("reports/2026/file.csv")
        mock_validate.assert_called_once_with(
            source="reports/2026/file.csv", destination="path/to/file.csv"
        )

    def test_upload_sharepoint_copy_archive_option(self, s3: S3Client) -> None:
        """Copy calls archive_source_file when source_handling is archive."""
        with (
            patch.object(
                engine.UploadToSharePointEngine,
                "_download_file",
                return_value=b"file content",
            ) as mock_download,
            patch.object(
                engine.UploadToSharePointEngine,
                "_upload_file",
                return_value=FAKE_URL,
            ) as mock_upload_file,
            patch.object(
                engine.UploadToSharePointEngine, "_archive_source_file"
            ) as mock_archive_object,
            patch.object(
                engine.UploadToSharePointEngine, "_validate_plan"
            ) as mock_validate,
        ):
            upload_sp_engine = self.setup_engine("sharepoint", s3)
            result = upload_sp_engine.copy(
                source="reports/2026/file.csv",
                destination="path/to/file.csv",
                archive_folder="archive/path",
                source_handling="archive",
            )

        assert result.source == "reports/2026/file.csv"
        assert result.destination == "path/to/file.csv"
        assert result.content_size == len(b"file content")
        assert result.source_handling == "archive"
        assert result.status == "success"
        assert result.target_url == FAKE_URL
        mock_download.assert_called_once_with("reports/2026/file.csv")
        mock_upload_file.assert_called_once_with(
            b"file content", "path/to/file.csv", len(b"file content")
        )
        mock_validate.assert_called_once_with(
            source="reports/2026/file.csv", destination="path/to/file.csv"
        )
        mock_archive_object.assert_called_once_with(
            "reports/2026/file.csv", "archive/path", len(b"file content")
        )

    def test_upload_sharepoint_copy_archive_without_folder(self, s3: S3Client) -> None:
        """Copy raises when source_handling is archive but archive_folder is missing."""
        upload_sp_engine = self.setup_engine("sharepoint", s3)

        with pytest.raises(
            NoArchiveFolderGivenError,
            match="archive_folder must be provided",
        ):
            upload_sp_engine.copy(
                source="reports/2026/file.csv",
                destination="path/to/file.csv",
                source_handling="archive",
            )

    @pytest.mark.parametrize(
        ("exp_delete_calls", "delete"),
        [
            (1, True),
            (0, False),
        ],
    )
    def test_upload_sharepoint_copy_delete_option(
        self, exp_delete_calls: int, *, delete: bool, s3: S3Client
    ) -> None:
        """Test that copy executes the upload process without errors."""
        with (
            patch.object(
                engine.UploadToSharePointEngine,
                "_download_file",
                return_value=b"file content",
            ) as mock_download,
            patch.object(
                engine.UploadToSharePointEngine, "_upload_file", return_value=FAKE_URL
            ) as mock_upload_file,
            patch.object(
                engine.UploadToSharePointEngine, "_delete_source_file"
            ) as mock_delete_object,
            patch.object(
                engine.UploadToSharePointEngine, "_validate_plan"
            ) as mock_validate,
        ):
            upload_sp_engine = self.setup_engine("sharepoint", s3)
            result = upload_sp_engine.copy(
                source="reports/2026/file.csv",
                destination="path/to/file.csv",
                source_handling="delete" if delete else "none",
            )

        assert result.source == "reports/2026/file.csv"
        assert result.destination == "path/to/file.csv"
        assert result.content_size == len(b"file content")
        assert result.source_handling == ("delete" if delete else "none")
        assert result.status == "success"
        assert result.target_url == FAKE_URL
        mock_download.assert_called_once_with("reports/2026/file.csv")
        mock_upload_file.assert_called_once_with(
            b"file content", "path/to/file.csv", len(b"file content")
        )
        mock_validate.assert_called_once_with(
            source="reports/2026/file.csv", destination="path/to/file.csv"
        )
        assert mock_delete_object.call_count == exp_delete_calls

    def test_upload_sharepoint_copy_no_delete_option(self, s3: S3Client) -> None:
        """Test that copy executes the upload process without errors."""
        with (
            patch.object(
                engine.UploadToSharePointEngine,
                "_download_file",
                return_value=b"file content",
            ) as mock_download,
            patch.object(
                engine.UploadToSharePointEngine, "_upload_file", return_value=FAKE_URL
            ) as mock_upload_file,
            patch.object(
                engine.UploadToSharePointEngine, "_delete_source_file"
            ) as mock_delete_object,
            patch.object(
                engine.UploadToSharePointEngine, "_validate_plan"
            ) as mock_validate,
        ):
            upload_sharepoint_engine = self.setup_engine("sharepoint", s3)
            result = upload_sharepoint_engine.copy(
                source="reports/2026/file.csv", destination="path/to/file.csv"
            )

        assert result.source == "reports/2026/file.csv"
        assert result.destination == "path/to/file.csv"
        assert result.content_size == len(b"file content")
        assert result.source_handling == "none"
        assert result.status == "success"
        assert result.target_url == FAKE_URL
        mock_download.assert_called_once_with("reports/2026/file.csv")
        mock_upload_file.assert_called_once_with(
            b"file content", "path/to/file.csv", len(b"file content")
        )
        mock_validate.assert_called_once_with(
            source="reports/2026/file.csv", destination="path/to/file.csv"
        )
        assert mock_delete_object.call_count == 0

    def test_upload_s3_list_source_files(self, s3: S3Client) -> None:
        """list_source_files returns all S3 object keys from the source bucket."""
        with patch.object(
            SharePointConnector,
            "list_files",
            return_value=[
                FileObject(
                    path="file1.csv",
                    name="file1.csv",
                    created_datetime=None,
                    last_modified_datetime=None,
                ),
                FileObject(
                    path="file2.csv",
                    name="file2.csv",
                    created_datetime=None,
                    last_modified_datetime=None,
                ),
            ],
        ) as mock_list:
            upload_s3_engine = self.setup_engine("s3", s3)
            files = upload_s3_engine.list_source_files(
                ["/folder/", "other/folder/", "another/folder"],
                [".CSV", "csv"],
                [".XlSx"],
            )

        assert [file.path for file in files] == ["file1.csv", "file2.csv"]

        mock_list.assert_called_once_with(
            folders=["folder", "other/folder", "another/folder"],
            include_ext=["csv", "csv"],
            exclude_ext=["xlsx"],
        )

    def test_upload_s3_validate_plan_valid(self, s3: S3Client) -> None:
        """Test that validate_plan returns True for valid plans."""
        upload_s3_engine = self.setup_engine("s3", s3)

        with (
            patch.object(S3Connector, "check_bucket_exists"),
            patch.object(SharePointConnector, "check_object_exists"),
        ):
            upload_s3_engine._validate_plan(
                source="reports/2026/file.csv", destination="path/to/file.csv"
            )
        assert True  #  No exceptions raised

    @pytest.mark.parametrize(
        ("object_to_fail", "method_to_fail"),
        [
            (S3Connector, "check_bucket_exists"),
            (SharePointConnector, "check_object_exists"),
        ],
    )
    def test_upload_s3_validate_plan_invalid(
        self,
        object_to_fail: type[SharePointConnector | S3Connector],
        method_to_fail: str,
        s3: S3Client,
    ) -> None:
        """Test that validate_plan raises ProcessingError for an invalid plan."""
        upload_s3_engine = self.setup_engine("s3", s3)

        with (
            patch.object(S3Connector, "check_bucket_exists"),
            patch.object(SharePointConnector, "check_object_exists"),
            patch.object(
                object_to_fail,
                method_to_fail,
                side_effect=ProcessingError("Validation failed"),
            ),
            pytest.raises(ProcessingError) as exc_info,
        ):
            upload_s3_engine._validate_plan(
                source="reports/2026/file.csv", destination="path/to/file.csv"
            )

        assert "Validation failed" in str(exc_info.value)
        assert "Validation failed with 1 error(s)" in str(exc_info.value)

    def test_upload_s3_validation_plan_multi_invalid(self, s3: S3Client) -> None:
        """Test that validate_plan raises ProcessingError for multiple issues."""
        upload_s3_engine = self.setup_engine("s3", s3)

        with (
            patch.object(
                S3Connector,
                "check_bucket_exists",
                side_effect=ProcessingError("S3 validation failed"),
            ),
            patch.object(
                SharePointConnector,
                "check_object_exists",
                side_effect=ProcessingError("SharePoint validation failed"),
            ),
            pytest.raises(ProcessingError) as exc_info,
        ):
            upload_s3_engine._validate_plan(
                source="reports/2026/file.csv", destination="path/to/file.csv"
            )

        assert "S3 validation failed" in str(exc_info.value)
        assert "SharePoint validation failed" in str(exc_info.value)
        assert "Validation failed with 2 error(s)" in str(exc_info.value)

    def test_upload_s3_download_file(self, s3: S3Client) -> None:
        """Test that download_file fetches the correct bytes from SharePoint."""
        with (
            patch.object(
                SharePointConnector, "update_with_file_path"
            ) as mock_update_filepath,
            patch.object(SharePointConnector, "set_download_url") as mock_download_url,
            patch.object(
                SharePointConnector, "fetch_file", return_value=b"file content"
            ) as mock_fetch_file,
        ):
            upload_s3_engine = self.setup_engine("s3", s3)
            data = upload_s3_engine._download_file(SP_FILE_PATH)

        assert data == b"file content"
        mock_update_filepath.assert_called_once_with(SP_FILE_PATH)
        mock_download_url.assert_called_once_with()
        mock_fetch_file.assert_called_once_with()

    def test_upload_s3_upload_file(self, s3: S3Client) -> None:
        """Test that upload_file calls the correct S3 methods."""
        with (
            patch.object(S3Connector, "set_key") as mock_update_key,
            patch.object(S3Connector, "upload_to_s3") as mock_upload_to_s3,
            patch.object(S3Connector, "verify_uploaded_object") as mock_verify_upload,
        ):
            upload_s3_engine = self.setup_engine("s3", s3)
            target_url = upload_s3_engine._upload_file(
                b"Test content", SP_FILE_PATH, len(b"Test content")
            )

        mock_update_key.assert_called_once_with(SP_FILE_PATH)
        mock_upload_to_s3.assert_called_once_with(b"Test content")
        mock_verify_upload.assert_called_once_with(len(b"Test content"), "destination")
        assert target_url == f"s3://{S3_BUCKET_NAME}/{SP_FILE_PATH}"

    def test_upload_s3_copy_empty_file(self, s3: S3Client) -> None:
        """Copy calls archive_source_file when source_handling is archive."""
        with (
            patch.object(
                engine.UploadToS3Engine,
                "_download_file",
                return_value=b"",
            ) as mock_download,
            patch.object(engine.UploadToS3Engine, "_validate_plan") as mock_validate,
        ):
            upload_s3_engine = self.setup_engine("s3", s3)
            result = upload_s3_engine.copy(
                source="reports/2026/file.csv",
                destination="path/to/file.csv",
                archive_folder="archive/path",
                source_handling="archive",
            )

        assert result.source == "reports/2026/file.csv"
        assert result.destination == "path/to/file.csv"
        assert result.content_size == 0
        assert result.source_handling == "archive"
        assert result.status == "skipped"
        assert result.target_url == ""
        mock_download.assert_called_once_with("reports/2026/file.csv")
        mock_validate.assert_called_once_with(
            source="reports/2026/file.csv", destination="path/to/file.csv"
        )

    def test_upload_s3_copy_archive_option(self, s3: S3Client) -> None:
        """Copy calls archive_source_file when source_handling is archive."""
        with (
            patch.object(
                engine.UploadToS3Engine,
                "_download_file",
                return_value=b"file content",
            ) as mock_download,
            patch.object(
                engine.UploadToS3Engine,
                "_upload_file",
                return_value=f"s3://{S3_BUCKET_NAME}/{SP_FILE_PATH}",
            ) as mock_upload_file,
            patch.object(
                engine.UploadToS3Engine, "_archive_source_file"
            ) as mock_archive_object,
            patch.object(engine.UploadToS3Engine, "_validate_plan") as mock_validate,
        ):
            upload_s3_engine = self.setup_engine("s3", s3)
            result = upload_s3_engine.copy(
                source="reports/2026/file.csv",
                destination="path/to/file.csv",
                archive_folder="archive/path",
                source_handling="archive",
            )

        assert result.source == "reports/2026/file.csv"
        assert result.destination == "path/to/file.csv"
        assert result.content_size == len(b"file content")
        assert result.source_handling == "archive"
        assert result.status == "success"
        assert result.target_url == f"s3://{S3_BUCKET_NAME}/{SP_FILE_PATH}"
        mock_download.assert_called_once_with("reports/2026/file.csv")
        mock_upload_file.assert_called_once_with(
            b"file content", "path/to/file.csv", len(b"file content")
        )
        mock_validate.assert_called_once_with(
            source="reports/2026/file.csv", destination="path/to/file.csv"
        )
        mock_archive_object.assert_called_once_with(
            "reports/2026/file.csv", "archive/path", len(b"file content")
        )

    def test_upload_s3_copy_archive_without_folder(self, s3: S3Client) -> None:
        """Copy raises when source_handling is archive but archive_folder is missing."""
        upload_s3_engine = self.setup_engine("s3", s3)

        with pytest.raises(
            NoArchiveFolderGivenError,
            match="archive_folder must be provided",
        ):
            upload_s3_engine.copy(
                source="reports/2026/file.csv",
                destination="path/to/file.csv",
                source_handling="archive",
            )

    @pytest.mark.parametrize(
        ("exp_delete_calls", "delete"),
        [
            (1, True),
            (0, False),
        ],
    )
    def test_upload_s3_copy_delete_option(
        self, exp_delete_calls: int, *, delete: bool, s3: S3Client
    ) -> None:
        """Test that copy executes the upload process without errors."""
        with (
            patch.object(
                engine.UploadToS3Engine,
                "_download_file",
                return_value=b"file content",
            ) as mock_download,
            patch.object(
                engine.UploadToS3Engine,
                "_upload_file",
                return_value=f"s3://{S3_BUCKET_NAME}/{SP_FILE_PATH}",
            ) as mock_upload_file,
            patch.object(
                engine.UploadToS3Engine, "_delete_source_file"
            ) as mock_delete_object,
            patch.object(engine.UploadToS3Engine, "_validate_plan") as mock_validate,
        ):
            upload_s3_engine = self.setup_engine("s3", s3)
            result = upload_s3_engine.copy(
                source="reports/2026/file.csv",
                destination="path/to/file.csv",
                source_handling="delete" if delete else "none",
            )

        assert result.source == "reports/2026/file.csv"
        assert result.destination == "path/to/file.csv"
        assert result.content_size == len(b"file content")
        assert result.source_handling == ("delete" if delete else "none")
        assert result.status == "success"
        assert result.target_url == f"s3://{S3_BUCKET_NAME}/{SP_FILE_PATH}"
        mock_download.assert_called_once_with("reports/2026/file.csv")
        mock_upload_file.assert_called_once_with(
            b"file content", "path/to/file.csv", len(b"file content")
        )
        mock_validate.assert_called_once_with(
            source="reports/2026/file.csv", destination="path/to/file.csv"
        )
        assert mock_delete_object.call_count == exp_delete_calls

    def test_upload_s3_copy_no_delete_option(self, s3: S3Client) -> None:
        """Test that copy executes the upload process without errors."""
        with (
            patch.object(
                engine.UploadToS3Engine,
                "_download_file",
                return_value=b"file content",
            ) as mock_download,
            patch.object(
                engine.UploadToS3Engine,
                "_upload_file",
                return_value=f"s3://{S3_BUCKET_NAME}/{SP_FILE_PATH}",
            ) as mock_upload_file,
            patch.object(
                engine.UploadToS3Engine, "_delete_source_file"
            ) as mock_delete_object,
            patch.object(engine.UploadToS3Engine, "_validate_plan") as mock_validate,
        ):
            upload_s3_engine = self.setup_engine("s3", s3)
            result = upload_s3_engine.copy(
                source="reports/2026/file.csv", destination="path/to/file.csv"
            )

        assert result.source == "reports/2026/file.csv"
        assert result.destination == "path/to/file.csv"
        assert result.content_size == len(b"file content")
        assert result.source_handling == "none"
        assert result.status == "success"
        assert result.target_url == f"s3://{S3_BUCKET_NAME}/{SP_FILE_PATH}"
        mock_download.assert_called_once_with("reports/2026/file.csv")
        mock_upload_file.assert_called_once_with(
            b"file content", "path/to/file.csv", len(b"file content")
        )
        mock_validate.assert_called_once_with(
            source="reports/2026/file.csv", destination="path/to/file.csv"
        )
        assert mock_delete_object.call_count == 0

    def test_upload_s3_archive_source_file(self, s3: S3Client) -> None:
        """archive_source_file copies sourceto archive folder path in SharePoint."""
        archive_folder = "archive/reports/2026"

        with (
            patch.object(
                SharePointConnector, "set_archive_url"
            ) as mock_set_archive_url,
            patch.object(SharePointConnector, "archive_file") as mock_archive_file,
        ):
            upload_s3_engine = self.setup_engine("s3", s3)
            upload_s3_engine._archive_source_file(SP_FILE_PATH, archive_folder, 123)

        mock_set_archive_url.assert_called_once_with(archive_folder)
        mock_archive_file.assert_called_once_with(123)

    def test_upload_s3_delete_source_file(self, s3: S3Client) -> None:
        """Test that delete_source_file calls the correct SharePoint method."""
        with (
            patch.object(
                SharePointConnector, "update_with_file_path"
            ) as mock_update_filepath,
            patch.object(SharePointConnector, "delete_file") as mock_delete_object,
        ):
            upload_s3_engine = self.setup_engine("s3", s3)
            upload_s3_engine._delete_source_file(SP_FILE_PATH)

        mock_update_filepath.assert_called_once_with(SP_FILE_PATH)
        mock_delete_object.assert_called_once_with()
