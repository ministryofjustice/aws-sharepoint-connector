"""Unit tests for the sharepoint module."""

import logging
from datetime import UTC, datetime
from io import BytesIO
from pathlib import PurePosixPath
from typing import Literal
from unittest.mock import call, patch

import pytest
import requests

from aws_sharepoint_connector.config import SecretConfig
from aws_sharepoint_connector.constants import FILE_SIZE_TOLERANCE
from aws_sharepoint_connector.exceptions import (
    FileSizeMismatchError,
    IncorrectObjectTypeError,
    NoFileSizeError,
    NoLibraryError,
    NoSiteError,
    ObjectNotFoundError,
    ProcessingError,
)
from aws_sharepoint_connector.output_models import FileObject
from aws_sharepoint_connector.sharepoint import SharePointConnector
from tests import test_utils as utils

SP_SITE = utils.SP_SITE  # "analytics-site"
SP_LIBRARY = utils.SP_LIBRARY  # "Documents"
SP_FILE_PATH = utils.SP_FILE_PATH  # "reports/2026/file1.csv"
SP_FILE_PATH_MSG = utils.SP_FILE_PATH_MSG  # "reports/2026/file1.msg"
SP_FILE_NAME = utils.SP_FILE_NAME  # "file1.csv"
SP_FILE_PATH_NO_DIR = "file6.csv"

# Expected base URL after update_with_file_path(SP_FILE_PATH)
EXPECTED_BASE_URL = (
    "https://graph.microsoft.com/v1.0/drives/fake-drive-id"
    "/root:/reports/2026/file1.csv:"
)


def make_connector() -> SharePointConnector:
    """Create a SharePointConnector with patched HTTP calls."""
    with utils.sharepoint_connector_patches():
        return SharePointConnector(
            secrets=SecretConfig(),  # type: ignore[call-arg]
            library=utils.make_sharepoint_library(),
        )


def test_sharepoint_connector_initialization() -> None:
    """Test that SharePointConnector sets up headers and drive_id on init."""
    connector = make_connector()

    assert connector.headers == {
        "Authorization": "Bearer fake-token",
        "Accept": "application/json",
    }
    assert connector.drive_id == "fake-drive-id"
    assert connector.file_path == ""
    assert connector.base_url == ""


def test_set_graph_headers() -> None:
    """Test that set_graph_headers populates the correct auth headers."""
    connector = make_connector()
    with utils.sharepoint_connector_patches():
        connector.set_graph_headers()

    assert connector.headers == {
        "Authorization": "Bearer fake-token",
        "Accept": "application/json",
    }


def test_get_site_id_success() -> None:
    """Test that get_site_id returns the site id and calls the correct URL."""
    connector = make_connector()

    with patch(
        "aws_sharepoint_connector.sharepoint.requests.get",
        return_value=utils.mock_site_id_response(),
    ) as mock_get:
        site_id = connector.get_site_id()

    assert site_id == "fake-site-id"
    assert mock_get.call_count == 1
    assert mock_get.call_args[0][0] == (
        "https://graph.microsoft.com/v1.0/sites/"
        "organisation.sharepoint.com:/sites/analytics-site"
    )
    assert mock_get.call_args[1]["headers"] == {
        "Authorization": "Bearer fake-token",
        "Accept": "application/json",
    }


def test_get_site_id_missing_id() -> None:
    """Test that get_site_id raises NoSiteError when Graph omits 'id'."""
    connector = make_connector()

    with (
        patch(
            "aws_sharepoint_connector.sharepoint.requests.get",
            return_value=utils.build_response(status_code=200, json_body={}),
        ),
        pytest.raises(NoSiteError, match="no site ID"),
    ):
        connector.get_site_id()


def test_get_drive_id_success() -> None:
    """Test that get_drive_id returns the drive id and calls the correct URL."""
    connector = make_connector()

    with patch(
        "aws_sharepoint_connector.sharepoint.requests.get",
        side_effect=[
            utils.mock_site_id_response(),
            utils.mock_drive_id_response(content="complete"),
        ],
    ) as mock_get:
        connector.set_drive_id()

    assert connector.drive_id == "fake-drive-id"
    assert mock_get.call_count == 2
    assert mock_get.call_args_list[0].args[0] == (
        "https://graph.microsoft.com/v1.0/sites/"
        "organisation.sharepoint.com:/sites/analytics-site"
    )
    assert mock_get.call_args_list[0].kwargs["headers"] == {
        "Authorization": "Bearer fake-token",
        "Accept": "application/json",
    }
    assert mock_get.call_args_list[1].args[0] == (
        "https://graph.microsoft.com/v1.0/sites/fake-site-id/drives"
    )
    assert mock_get.call_args_list[1].kwargs["headers"] == {
        "Authorization": "Bearer fake-token",
        "Accept": "application/json",
    }


@pytest.mark.parametrize(
    "exception",
    [
        requests.HTTPError("Mock HTTP error"),
        ValueError("Mock value error"),
    ],
)
def test_set_drive_id_error(exception: Exception) -> None:
    """Test that set_drive_id raises ProcessingError when drive retrieval fails."""
    with (
        utils.sharepoint_connector_patches(),
        patch(
            "aws_sharepoint_connector.sharepoint.SharePointConnector.get_site_id",
            side_effect=exception,
        ),
        pytest.raises(ProcessingError),
    ):
        make_connector()


def test_set_drive_id_no_library_error() -> None:
    """Test that set_drive_id wraps NoLibraryError from auth.get_drive_id."""
    with (
        utils.sharepoint_connector_patches(),
        patch(
            "aws_sharepoint_connector.auth.get_drive_id",
            side_effect=NoLibraryError("Library 'Documents' not found on site 'x'"),
        ),
        pytest.raises(ProcessingError, match="Could not connect to SharePoint library"),
    ):
        make_connector()


def test_set_base_url() -> None:
    """Test that set_base_url constructs the expected Graph API base URL."""
    connector = make_connector()

    connector.update_with_file_path(SP_FILE_PATH)
    connector.set_base_url()

    assert connector.base_url == EXPECTED_BASE_URL


def test_update_with_file_path() -> None:
    """Test that update_with_file_path stores path and derives base_url."""
    connector = make_connector()

    connector.update_with_file_path(SP_FILE_PATH)

    assert connector.file_path == SP_FILE_PATH
    assert connector.base_url == EXPECTED_BASE_URL


def test_set_upload_url() -> None:
    """Test that set_upload_url stores the correct upload URL."""
    connector = make_connector()

    connector.update_with_file_path(SP_FILE_PATH)

    with patch(
        "aws_sharepoint_connector.sharepoint.requests.post",
        return_value=utils.mock_upload_url_response(),
    ) as mock_post:
        connector.set_upload_url()

    assert connector.upload_url == "https://fake-upload-url"
    assert mock_post.call_count == 1
    assert mock_post.call_args[0][0] == (
        "https://graph.microsoft.com/v1.0/drives/fake-drive-id"
        "/root:/reports/2026/file1.csv:/createUploadSession"
    )
    assert mock_post.call_args[1]["headers"] == {
        "Authorization": "Bearer fake-token",
        "Accept": "application/json",
    }
    assert mock_post.call_args[1]["json"] == {
        "item": {
            "@microsoft.graph.conflictBehavior": "replace",
            "name": "file1.csv",
        }
    }


def test_set_upload_url_request_error() -> None:
    """set_upload_url raises ProcessingError when upload session creation fails."""
    connector = make_connector()

    connector.update_with_file_path(SP_FILE_PATH)

    with (
        patch(
            "aws_sharepoint_connector.sharepoint.requests.post",
            side_effect=requests.RequestException("network error"),
        ),
        pytest.raises(
            ProcessingError,
            match="Failed to create SharePoint upload session",
        ),
    ):
        connector.set_upload_url()


def test_set_download_url() -> None:
    """Test that set_download_url builds the correct content URL."""
    connector = make_connector()

    connector.update_with_file_path(SP_FILE_PATH)
    connector.set_download_url()

    assert connector.download_url == (
        "https://graph.microsoft.com/v1.0/drives/fake-drive-id"
        "/root:/reports/2026/file1.csv:/content"
    )


def test_set_archive_url() -> None:
    """Test that set_archive_url builds the correct archive URL."""
    connector = make_connector()

    connector.update_with_file_path(SP_FILE_PATH)
    connector.set_archive_url("archive/reports/2026/")

    assert connector.archive_url == (
        "https://graph.microsoft.com/v1.0/drives/fake-drive-id"
        "/root:/archive/reports/2026/file1.csv:/content"
    )


@pytest.mark.parametrize(
    ("folders", "include_ext", "exclude_ext", "expected_files"),
    [
        (
            ["include"],
            [],
            [],
            [
                "include/a.csv",
                "include/c.xlsx",
                "include/subfolder/b.csv",
            ],
        ),
        (
            ["include"],
            None,
            None,
            ["include/a.csv", "include/c.xlsx", "include/subfolder/b.csv"],
        ),
        (
            ["include"],
            ["csv", "xlsx"],
            None,
            ["include/a.csv", "include/c.xlsx", "include/subfolder/b.csv"],
        ),
        (["include"], None, ["csv", "xlsx"], []),
        (["include"], ["csv"], ["csv", "xlsx"], []),
        (
            ["include", "also_include"],
            [],
            [],
            [
                "include/a.csv",
                "include/c.xlsx",
                "also_include/d.csv",
                "also_include/e.xlsx",
                "also_include/f.pdf",
                "include/subfolder/b.csv",
                "also_include/subfolder/g.csv",
            ],
        ),
        (
            ["include", "also_include"],
            None,
            None,
            [
                "include/a.csv",
                "include/c.xlsx",
                "also_include/d.csv",
                "also_include/e.xlsx",
                "also_include/f.pdf",
                "include/subfolder/b.csv",
                "also_include/subfolder/g.csv",
            ],
        ),
        (
            ["include", "also_include"],
            ["csv", "xlsx"],
            None,
            [
                "include/a.csv",
                "include/c.xlsx",
                "also_include/d.csv",
                "also_include/e.xlsx",
                "include/subfolder/b.csv",
                "also_include/subfolder/g.csv",
            ],
        ),
        (
            ["include", "also_include"],
            None,
            ["csv", "xlsx"],
            ["also_include/f.pdf"],
        ),
        (
            ["include", "also_include"],
            ["csv"],
            ["csv", "xlsx"],
            [],
        ),
        (
            None,
            None,
            None,
            [
                "include/a.csv",
                "include/c.xlsx",
                "also_include/d.csv",
                "also_include/e.xlsx",
                "also_include/f.pdf",
                "include/subfolder/b.csv",
                "also_include/subfolder/g.csv",
            ],
        ),
        (
            [],
            [],
            [],
            [
                "include/a.csv",
                "include/c.xlsx",
                "also_include/d.csv",
                "also_include/e.xlsx",
                "also_include/f.pdf",
                "include/subfolder/b.csv",
                "also_include/subfolder/g.csv",
            ],
        ),
    ],
)
def test_list_files_success(
    folders: list[str] | None,
    include_ext: list[str] | None,
    exclude_ext: list[str] | None,
    expected_files: list[str],
) -> None:
    """list_files returns file names from the library root, excluding folders."""
    connector = make_connector()
    root_page = utils.mock_list_files_response(
        file_names=[],
        folder_names=["include", "also_include"],
    )
    include_folder = utils.mock_list_files_response(
        file_names=["a.csv", "c.xlsx"],
        folder_names=["subfolder"],
    )
    also_include_folder = utils.mock_list_files_response(
        file_names=["d.csv", "e.xlsx", "f.pdf"],
        folder_names=["subfolder"],
    )
    include_subfolder = utils.mock_list_files_response(
        file_names=["b.csv"],
    )
    also_include_subfolder = utils.mock_list_files_response(
        file_names=["g.csv"],
    )

    if folders in (None, []):
        side_effect = [
            root_page,
            include_folder,
            also_include_folder,
            include_subfolder,
            also_include_subfolder,
        ]
    elif folders == ["include"]:
        side_effect = [
            include_folder,
            include_subfolder,
        ]
    elif folders == ["include", "also_include"]:
        side_effect = [
            include_folder,
            also_include_folder,
            include_subfolder,
            also_include_subfolder,
        ]
    else:
        side_effect = []

    with patch(
        "aws_sharepoint_connector.sharepoint.requests.get",
        side_effect=side_effect,
    ):
        result = connector.list_files(
            folders=folders, include_ext=include_ext, exclude_ext=exclude_ext
        )
    assert [file.path for file in result] == expected_files


def test_list_files_returns_file_object_metadata() -> None:
    """list_files returns the expected file metadata."""
    connector = make_connector()
    response = utils.build_response(
        status_code=200,
        json_body={
            "value": [
                {
                    "name": "a.csv",
                    "createdDateTime": "2026-01-01T10:00:00Z",
                    "lastModifiedDateTime": "2026-01-01T10:00:01Z",
                }
            ]
        },
    )
    with patch(
        "aws_sharepoint_connector.sharepoint.requests.get",
        return_value=response,
    ):
        result = connector.list_files()
        assert len(result) == 1
        actual_file = result[0]
        expected_result = FileObject(
            name="a.csv",
            path="a.csv",
            created_datetime=datetime(2026, 1, 1, 10, 0, 0, tzinfo=UTC),
            last_modified_datetime=datetime(2026, 1, 1, 10, 0, 1, tzinfo=UTC),
        )
    assert actual_file == expected_result


@pytest.mark.parametrize(
    (
        "case",
        "folders",
        "expected_files",
        "expected_urls",
    ),
    [
        (
            "duplicate-seeds",
            ["folder", "folder"],
            [
                "folder/root.csv",
                "folder/nested/inner.csv",
                "folder/nested/folder/deep.csv",
            ],
            [
                "https://graph.microsoft.com/v1.0/drives/fake-drive-id/root:/folder:/children?$select=name,folder,createdDateTime,lastModifiedDateTime",
                "https://graph.microsoft.com/v1.0/drives/fake-drive-id/root:/folder/nested:/children?$select=name,folder,createdDateTime,lastModifiedDateTime",
                "https://graph.microsoft.com/v1.0/drives/fake-drive-id/root:/folder/nested/folder:/children?$select=name,folder,createdDateTime,lastModifiedDateTime",
            ],
        ),
        (
            "overlap-descendant-first",
            ["folder/nested/folder", "folder", "folder/nested"],
            [
                "folder/nested/folder/deep.csv",
                "folder/root.csv",
                "folder/nested/inner.csv",
            ],
            [
                "https://graph.microsoft.com/v1.0/drives/fake-drive-id/root:/folder/nested/folder:/children?$select=name,folder,createdDateTime,lastModifiedDateTime",
                "https://graph.microsoft.com/v1.0/drives/fake-drive-id/root:/folder:/children?$select=name,folder,createdDateTime,lastModifiedDateTime",
                "https://graph.microsoft.com/v1.0/drives/fake-drive-id/root:/folder/nested:/children?$select=name,folder,createdDateTime,lastModifiedDateTime",
            ],
        ),
        (
            "overlap-ancestor-first",
            ["folder", "folder/nested", "folder/nested/folder"],
            [
                "folder/root.csv",
                "folder/nested/inner.csv",
                "folder/nested/folder/deep.csv",
            ],
            [
                "https://graph.microsoft.com/v1.0/drives/fake-drive-id/root:/folder:/children?$select=name,folder,createdDateTime,lastModifiedDateTime",
                "https://graph.microsoft.com/v1.0/drives/fake-drive-id/root:/folder/nested:/children?$select=name,folder,createdDateTime,lastModifiedDateTime",
                "https://graph.microsoft.com/v1.0/drives/fake-drive-id/root:/folder/nested/folder:/children?$select=name,folder,createdDateTime,lastModifiedDateTime",
            ],
        ),
    ],
)
def test_list_files_seed_traversal_behaviors(
    case: str,
    folders: list[str],
    expected_files: list[str],
    expected_urls: list[str],
) -> None:
    """Seed traversal covers provided order, duplicates, and overlaps."""
    connector = make_connector()

    folder_page = utils.mock_list_files_response(
        file_names=["root.csv"],
        folder_names=["nested"],
    )
    nested_page = utils.mock_list_files_response(
        file_names=["inner.csv"],
        folder_names=["folder"],
    )
    nested_folder_page = utils.mock_list_files_response(file_names=["deep.csv"])

    if case == "duplicate-seeds":
        side_effect = [folder_page, nested_page, nested_folder_page]
    elif case == "overlap-descendant-first":
        side_effect = [nested_folder_page, folder_page, nested_page]
    else:
        side_effect = [folder_page, nested_page, nested_folder_page]

    with patch(
        "aws_sharepoint_connector.sharepoint.requests.get",
        side_effect=side_effect,
    ) as mock_get:
        result = connector.list_files(folders=folders)

    assert [file.path for file in result] == expected_files

    actual_urls = [call_args.args[0] for call_args in mock_get.call_args_list]

    assert actual_urls == expected_urls
    assert len(actual_urls) == len(set(actual_urls))


def test_list_files_pagination() -> None:
    """list_files follows @odata.nextLink to return all pages of results."""
    page1 = utils.mock_list_files_response(
        file_names=["a.csv"], next_link="https://graph.microsoft.com/v1.0/nextpage"
    )
    page2 = utils.mock_list_files_response(file_names=["b.csv", "c.csv"])
    connector = make_connector()
    with patch(
        "aws_sharepoint_connector.sharepoint.requests.get",
        side_effect=[page1, page2],
    ):
        files = connector.list_files()
    assert [file.path for file in files] == ["a.csv", "b.csv", "c.csv"]


def test_list_files_recurses_into_folders() -> None:
    """list_files includes files found in nested folders."""
    root_page = utils.mock_list_files_response(
        file_names=[],
        folder_names=["scenario_1"],
    )
    child_page = utils.mock_list_files_response(
        file_names=["a.csv", "b.csv"],
    )

    connector = make_connector()
    with patch(
        "aws_sharepoint_connector.sharepoint.requests.get",
        side_effect=[root_page, child_page],
    ):
        files = connector.list_files()

    assert [file.path for file in files] == ["scenario_1/a.csv", "scenario_1/b.csv"]


def test_list_files_request_error() -> None:
    """list_files raises ProcessingError when the listing request fails."""
    connector = make_connector()
    with (
        patch(
            "aws_sharepoint_connector.sharepoint.requests.get",
            side_effect=requests.RequestException("timeout"),
        ),
        pytest.raises(
            ProcessingError, match="Failed to list files in SharePoint library"
        ),
    ):
        connector.list_files()


@pytest.mark.parametrize(
    ("object_type", "object_name"),
    [
        ("file", SP_FILE_NAME),
        ("folder", "2026"),
    ],
)
def test_check_object_exists_success(
    object_type: Literal["file", "folder"], object_name: str
) -> None:
    """check_object_exists does not raise when the object is present."""
    connector = make_connector()
    response = utils.mock_check_object_response(200, object_name, object_type)
    with patch(
        "aws_sharepoint_connector.sharepoint.requests.get",
        return_value=response,
    ):
        connector.check_object_exists(
            f"reports/{object_name}", object_type
        )  # should not raise


@pytest.mark.parametrize(
    ("object_type", "object_name", "match_message"),
    [
        ("file", SP_FILE_NAME, "File not found in SharePoint"),
        ("folder", "2026", "Folder not found in SharePoint"),
    ],
)
def test_check_object_exists_not_found(
    object_type: Literal["file", "folder"], object_name: str, match_message: str
) -> None:
    """check_object_exists raises ObjectNotFoundError when the file is absent."""
    connector = make_connector()
    with (
        patch(
            "aws_sharepoint_connector.sharepoint.requests.get",
            return_value=utils.build_response(status_code=404, json_body={}),
        ),
        pytest.raises(ObjectNotFoundError, match=match_message),
    ):
        connector.check_object_exists(object_name, object_type)


@pytest.mark.parametrize(
    ("object_type", "json_body", "input_path"),
    [
        (
            "file",
            {"name": "reports"},
            "reports",
        ),
        (
            "folder",
            {"name": "daily_report.csv"},
            "daily_report.csv",
        ),
    ],
)
def test_check_object_exists_incorrect_type(
    object_type: Literal["file", "folder"],
    json_body: dict[str, str],
    input_path: str,
) -> None:
    """check_object_exists raises IncorrectObjectTypeError if path is wrong type."""
    folder_as_file_response = utils.build_response(
        status_code=200,
        json_body=json_body,
    )
    with utils.sharepoint_connector_patches(
        extra_get_side_effects=[folder_as_file_response],
    ):
        connector = make_connector()
        with pytest.raises(
            IncorrectObjectTypeError,
            match=f"SharePoint path 'reports/{input_path}' exists but is not a"
            f" {object_type}",
        ):
            connector.check_object_exists(f"reports/{input_path}", object_type)


@pytest.mark.parametrize(
    "object_type",
    ["file", "folder"],
)
def test_check_object_exists_request_error(
    object_type: Literal["file", "folder"],
) -> None:
    """check_object_exists raises ProcessingError on a network error for file check."""
    connector = make_connector()
    with (
        patch(
            "aws_sharepoint_connector.sharepoint.requests.get",
            side_effect=requests.RequestException("network error"),
        ),
        pytest.raises(
            ProcessingError, match=f"Failed to check SharePoint {object_type} existence"
        ),
    ):
        connector.check_object_exists(SP_FILE_PATH, object_type)


def test_create_folder_posts_to_parent_children_endpoint() -> None:
    """create_folder posts the expected payload to the parent folder endpoint."""
    connector = make_connector()

    with patch(
        "aws_sharepoint_connector.sharepoint.requests.post",
        return_value=utils.build_response(status_code=201, json_body={}),
    ) as mock_post:
        connector.create_folder(PurePosixPath("reports/2026"))

    assert mock_post.call_count == 1
    assert mock_post.call_args.args[0] == (
        "https://graph.microsoft.com/v1.0/drives/fake-drive-id/root:/reports:/children"
    )
    assert mock_post.call_args.kwargs["headers"] == {
        "Authorization": "Bearer fake-token",
        "Accept": "application/json",
    }
    assert mock_post.call_args.kwargs["json"] == {
        "name": "2026",
        "folder": {},
        "@microsoft.graph.conflictBehavior": "fail",
    }


def test_create_folder_posts_to_root_children_endpoint_for_root_folder() -> None:
    """create_folder uses root children endpoint for top-level folder paths."""
    connector = make_connector()

    with patch(
        "aws_sharepoint_connector.sharepoint.requests.post",
        return_value=utils.build_response(status_code=201, json_body={}),
    ) as mock_post:
        connector.create_folder(PurePosixPath("reports"))

    assert mock_post.call_args.args[0] == (
        "https://graph.microsoft.com/v1.0/drives/fake-drive-id/root/children"
    )


def test_create_folder_request_error_raises_processing_error() -> None:
    """create_folder wraps request failures in ProcessingError."""
    connector = make_connector()

    with (
        patch(
            "aws_sharepoint_connector.sharepoint.requests.post",
            side_effect=requests.RequestException("network error"),
        ),
        pytest.raises(
            ProcessingError,
            match="Failed to create SharePoint folder 'reports/2026'",
        ),
    ):
        connector.create_folder(PurePosixPath("reports/2026"))


def test_create_folder_already_exists_is_ignored() -> None:
    """create_folder returns without raising when Graph reports already exists."""
    connector = make_connector()

    with patch(
        "aws_sharepoint_connector.sharepoint.requests.post",
        return_value=utils.build_response(status_code=409, json_body={}),
    ):
        connector.create_folder(PurePosixPath("reports/2026"))


def test_create_folder_http_error_raises_processing_error() -> None:
    """create_folder wraps HTTP status failures in ProcessingError."""
    connector = make_connector()

    with (
        patch(
            "aws_sharepoint_connector.sharepoint.requests.post",
            return_value=utils.build_response(status_code=500, json_body={}),
        ),
        pytest.raises(
            ProcessingError,
            match="Failed to create SharePoint folder 'reports/2026'",
        ),
    ):
        connector.create_folder(PurePosixPath("reports/2026"))


def test_create_missing_folders_creates_each_missing_segment() -> None:
    """create_missing_folders creates missing folders from the top down."""
    connector = make_connector()

    with (
        patch.object(
            SharePointConnector,
            "check_object_exists",
            side_effect=[
                ObjectNotFoundError("Folder not found in SharePoint: 'reports'"),
                ObjectNotFoundError("Folder not found in SharePoint: 'reports/2026'"),
            ],
        ) as mock_check,
        patch.object(SharePointConnector, "create_folder") as mock_create_folder,
    ):
        connector.create_missing_folders("reports/2026")

    assert mock_check.call_args_list == [
        call("reports", "folder"),
        call("reports/2026", "folder"),
    ]
    assert mock_create_folder.call_args_list == [
        call(PurePosixPath("reports")),
        call(PurePosixPath("reports/2026")),
    ]


def test_create_missing_folders_returns_for_current_directory() -> None:
    """create_missing_folders returns immediately for current directory marker."""
    connector = make_connector()

    with patch.object(SharePointConnector, "check_object_exists") as mock_check:
        connector.create_missing_folders(".")

    mock_check.assert_not_called()


def test_fetch_file_success() -> None:
    """Test that fetch_file returns the response bytes."""
    connector = make_connector()

    connector.update_with_file_path(SP_FILE_PATH)
    connector.set_download_url()

    with patch(
        "aws_sharepoint_connector.sharepoint.requests.get",
        return_value=utils.mock_fetch_file_response(200),
    ):
        data = connector.fetch_file()

    assert data == b"fake-file-content"


def test_fetch_file_not_found() -> None:
    """Test that fetch_file raises ObjectNotFoundError when the file is missing."""
    connector = make_connector()

    connector.update_with_file_path(SP_FILE_PATH)
    connector.set_download_url()

    with (
        patch(
            "aws_sharepoint_connector.sharepoint.requests.get",
            return_value=utils.mock_fetch_file_response(404),
        ),
        pytest.raises(ObjectNotFoundError, match="File not found in SharePoint"),
    ):
        connector.fetch_file()


def test_fetch_file_request_error() -> None:
    """Test that fetch_file raises ProcessingError on request errors."""
    connector = make_connector()

    connector.update_with_file_path(SP_FILE_PATH)
    connector.set_download_url()

    with (
        patch(
            "aws_sharepoint_connector.sharepoint.requests.get",
            side_effect=requests.RequestException("Mock request error"),
        ),
        pytest.raises(ProcessingError, match="Failed to fetch file from SharePoint"),
    ):
        connector.fetch_file()


@pytest.mark.parametrize(
    ("verify_type", "file_path", "expected_verify_url"),
    [
        (
            "destination",
            SP_FILE_PATH,
            (
                "https://graph.microsoft.com/v1.0/drives/fake-drive-id"
                "/root:/reports/2026/file1.csv:?$select=name,size,file,webUrl"
            ),
        ),
        (
            "destination",
            SP_FILE_PATH_NO_DIR,
            (
                "https://graph.microsoft.com/v1.0/drives/fake-drive-id"
                "/root:/file6.csv:?$select=name,size,file,webUrl"
            ),
        ),
        (
            "archive",
            SP_FILE_PATH,
            (
                "https://graph.microsoft.com/v1.0/drives/fake-drive-id"
                "/root:/archive/reports/2026/file1.csv:?$select=name,size,file,webUrl"
            ),
        ),
    ],
)
def test_verify_uploaded_file_success(
    verify_type: Literal["destination", "archive"],
    file_path: str,
    expected_verify_url: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that verify_uploaded_file succeeds when the uploaded file is present."""
    expected_size = 13
    file_name = file_path.rsplit("/", maxsplit=1)[-1]

    connector = make_connector()
    connector.update_with_file_path(file_path)
    connector.set_archive_url("archive/reports/2026/")  # for archive verification

    with (
        patch(
            "aws_sharepoint_connector.sharepoint.requests.get",
            return_value=utils.mock_verify_uploaded_file_response(
                200, file_name, expected_size
            ),
        ) as mock_verify,
        caplog.at_level(logging.INFO, logger="s3-sharepoint"),
    ):
        target_url = connector.verify_uploaded_file(
            expected_size, verify_type=verify_type
        )

    assert (
        f"Verified SharePoint upload for '{file_name}' ({expected_size} bytes)."
        in caplog.text
    )
    assert mock_verify.call_count == 1
    assert mock_verify.call_args[0][0] == expected_verify_url
    assert mock_verify.call_args[1]["headers"] == {
        "Authorization": "Bearer fake-token",
        "Accept": "application/json",
    }
    assert target_url == "https://contoso.sharepoint.com/sites/fake/file.csv"


def test_verify_uploaded_file_empty(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that verify_uploaded_file succeeds when uploaded file is empty."""
    expected_size = 0
    file_name = SP_FILE_PATH.rsplit("/", maxsplit=1)[-1]

    connector = make_connector()
    connector.update_with_file_path(SP_FILE_PATH)

    with (
        patch(
            "aws_sharepoint_connector.sharepoint.requests.get",
            return_value=utils.mock_verify_uploaded_file_response(
                200, file_name, expected_size
            ),
        ) as mock_verify,
        caplog.at_level(logging.INFO, logger="s3-sharepoint"),
    ):
        target_url = connector.verify_uploaded_file(
            expected_size, verify_type="destination"
        )

    assert (
        f"Verified SharePoint upload for '{file_name}' ({expected_size} bytes)."
        in caplog.text
    )
    assert mock_verify.call_count == 1
    assert mock_verify.call_args[0][0] == (
        "https://graph.microsoft.com/v1.0/drives/fake-drive-id"
        "/root:/reports/2026/file1.csv:?$select=name,size,file,webUrl"
    )
    assert mock_verify.call_args[1]["headers"] == {
        "Authorization": "Bearer fake-token",
        "Accept": "application/json",
    }
    assert target_url == "https://contoso.sharepoint.com/sites/fake/file.csv"


def test_verify_uploaded_not_found() -> None:
    """Test that verify_uploaded_file raises ObjectNotFoundError when file is absent."""
    connector = make_connector()

    connector.update_with_file_path(SP_FILE_PATH)

    with (
        patch(
            "aws_sharepoint_connector.sharepoint.requests.get",
            return_value=utils.build_response(status_code=404),
        ),
        pytest.raises(ObjectNotFoundError, match="Verification failed"),
    ):
        connector.verify_uploaded_file(expected_size=12, verify_type="destination")


def test_verify_uploaded_size_mismatch() -> None:
    """Test verify_uploaded_file raises FileSizeMismatchError if size does not match."""
    connector = make_connector()

    connector.update_with_file_path(SP_FILE_PATH)

    with (
        patch(
            "aws_sharepoint_connector.sharepoint.requests.get",
            return_value=utils.build_response(
                status_code=200,
                json_body={"name": SP_FILE_NAME, "size": 999, "file": {}},
            ),
        ),
        pytest.raises(FileSizeMismatchError, match="Verification failed"),
    ):
        connector.verify_uploaded_file(expected_size=12, verify_type="destination")


# json_body with no 'size' key
def test_verify_uploaded_size_msg_mismatch_tolerance() -> None:
    """Test verify_uploaded_file passes tolerance if size does not match for msg."""
    connector = make_connector()

    connector.update_with_file_path(SP_FILE_PATH_MSG)

    with (
        patch(
            "aws_sharepoint_connector.sharepoint.requests.get",
            return_value=utils.build_response(
                status_code=200,
                json_body={"name": SP_FILE_PATH_MSG, "size": 999, "file": {}},
            ),
        ),
    ):
        connector.verify_uploaded_file(expected_size=988, verify_type="destination")


@pytest.mark.parametrize("file_type", list(FILE_SIZE_TOLERANCE.keys()))
def test_verify_uploaded_size_non_msg_mismatch_tolerance(file_type: str) -> None:
    """Test verify_uploaded_file fails within tolerance if size does not match."""
    connector = make_connector()
    new_file_path = SP_FILE_PATH.replace("csv", file_type)
    connector.update_with_file_path(new_file_path)
    connector.update_with_file_path(SP_FILE_PATH)

    with (
        patch(
            "aws_sharepoint_connector.sharepoint.requests.get",
            return_value=utils.build_response(
                status_code=200,
                json_body={"name": new_file_path, "size": 200_000, "file": {}},
            ),
        ),
        pytest.raises(FileSizeMismatchError, match="Verification failed"),
    ):
        connector.verify_uploaded_file(expected_size=191_000, verify_type="destination")


@pytest.mark.parametrize("file_type", list(FILE_SIZE_TOLERANCE.keys()))
def test_verify_uploaded_size_custom_exact_match(
    file_type: str,
) -> None:
    """Test verify_uploaded_file fails within tolerance if size does not match."""
    connector = make_connector()
    new_file_path = SP_FILE_PATH.replace("csv", file_type)
    connector.update_with_file_path(new_file_path)

    with (
        patch(
            "aws_sharepoint_connector.sharepoint.requests.get",
            return_value=utils.build_response(
                status_code=200,
                json_body={"name": new_file_path, "size": 999, "file": {}},
            ),
        ),
    ):
        connector.verify_uploaded_file(expected_size=999, verify_type="destination")


def test_verify_uploaded_size_match() -> None:
    """Test verify_uploaded_file passes if exact match."""
    connector = make_connector()

    connector.update_with_file_path(SP_FILE_PATH)

    with (
        patch(
            "aws_sharepoint_connector.sharepoint.requests.get",
            return_value=utils.build_response(
                status_code=200,
                json_body={"name": SP_FILE_PATH_MSG, "size": 999, "file": {}},
            ),
        ),
    ):
        connector.verify_uploaded_file(expected_size=999, verify_type="destination")


def test_verify_no_size() -> None:
    """Test verify_uploaded_file fails if no size."""
    connector = make_connector()

    connector.update_with_file_path(SP_FILE_PATH)

    with (
        patch(
            "aws_sharepoint_connector.sharepoint.requests.get",
            return_value=utils.build_response(
                status_code=200,
                json_body={"name": SP_FILE_PATH_MSG, "file": {}},
            ),
        ),
        pytest.raises(NoFileSizeError, match="Item has no file size"),
    ):
        connector.verify_uploaded_file(expected_size=999, verify_type="destination")


def test_verify_uploaded_file_request_error() -> None:
    """Test that verify_uploaded_file raises ProcessingError on RequestException."""
    connector = make_connector()

    connector.update_with_file_path(SP_FILE_PATH)

    with (
        patch(
            "aws_sharepoint_connector.sharepoint.requests.get",
            side_effect=requests.RequestException("network error"),
        ),
        pytest.raises(ProcessingError, match="Failed to verify uploaded file"),
    ):
        connector.verify_uploaded_file(expected_size=12, verify_type="destination")


def test_upload_stream_in_chunks_success() -> None:
    """Test that a small payload is uploaded in a single chunk."""
    payload = b"chunk-content"

    with (
        utils.sharepoint_connector_patches(
            extra_post_side_effects=[utils.mock_upload_url_response()],
            extra_get_side_effects=[
                utils.mock_verify_uploaded_file_response(
                    200, SP_FILE_NAME, len(payload)
                ),
            ],
        ),
        patch(
            "aws_sharepoint_connector.sharepoint.requests.Session.get",
            return_value=utils.mock_get_next_start_response(0, len(payload)),
        ),
        patch(
            "aws_sharepoint_connector.sharepoint.requests.Session.put",
            return_value=utils.mock_session_put_response(),
        ) as mock_put,
    ):
        connector = make_connector()
        connector.update_with_file_path(SP_FILE_PATH)
        connector.set_upload_url()
        connector.upload_stream_in_chunks(BytesIO(payload), len(payload))

    assert mock_put.call_count == 1
    assert mock_put.call_args[1]["data"] == payload


def test_upload_stream_in_chunks_logs_only_new_progress_bands(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Multiple chunks in the same 10% band produce only one progress message."""
    payload = b"01234567890123456789"
    connector = make_connector()

    with (
        caplog.at_level(logging.INFO, logger="s3-sharepoint"),
        patch("aws_sharepoint_connector.sharepoint.CHUNK_SIZE", 1),
        patch(
            "aws_sharepoint_connector.sharepoint.requests.Session.get",
            return_value=utils.mock_get_next_start_response(0, len(payload)),
        ),
        patch(
            "aws_sharepoint_connector.sharepoint.requests.Session.put",
            return_value=utils.mock_session_put_response(),
        ) as mock_put,
    ):
        connector.upload_stream_in_chunks(BytesIO(payload), len(payload))

    assert [c.kwargs["data"] for c in mock_put.call_args_list] == [
        bytes([byte]) for byte in payload
    ]
    assert "SharePoint chunk upload progress: 2/20 bytes (10%)." in caplog.text
    assert "SharePoint chunk upload progress: 3/20 bytes (15%)." not in caplog.text


def test_upload_stream_in_chunks_empty(caplog: pytest.LogCaptureFixture) -> None:
    """Test that an empty file is skipped for upload."""
    payload = b""

    with (
        utils.sharepoint_connector_patches(
            extra_post_side_effects=[utils.mock_upload_url_response()],
            extra_get_side_effects=[
                utils.mock_verify_uploaded_file_response(
                    200, SP_FILE_NAME, len(payload)
                ),
            ],
        ),
        patch(
            "aws_sharepoint_connector.sharepoint.requests.Session.get",
            return_value=utils.mock_get_next_start_response(0, len(payload)),
        ) as mock_get,
        patch(
            "aws_sharepoint_connector.sharepoint.requests.Session.put",
            return_value=utils.mock_session_put_response(),
        ) as mock_put,
    ):
        connector = make_connector()
        connector.update_with_file_path(SP_FILE_PATH)
        connector.set_upload_url()
        connector.upload_stream_in_chunks(BytesIO(payload), len(payload))

    assert mock_put.call_count == 0
    assert mock_get.call_count == 0
    assert "Skipping upload of empty file." in caplog.text


def test_upload_stream_in_chunks_permanent_error_raises() -> None:
    """Test that a 400-range (non-429) response aborts the upload."""
    payload = b"chunk-content"

    with (
        utils.sharepoint_connector_patches(
            extra_post_side_effects=[utils.mock_upload_url_response()],
        ),
        patch(
            "aws_sharepoint_connector.sharepoint.requests.Session.get",
            return_value=utils.mock_get_next_start_response(0, len(payload)),
        ),
        patch(
            "aws_sharepoint_connector.sharepoint.requests.Session.put",
            return_value=utils.mock_session_put_response(status_code=403),
        ),
    ):
        connector = make_connector()
        connector.update_with_file_path(SP_FILE_PATH)
        connector.set_upload_url()
        with pytest.raises(ProcessingError, match="permanent HTTP 403"):
            connector.upload_stream_in_chunks(BytesIO(payload), len(payload))


def test_upload_stream_in_chunks_exceeds_retries_raises() -> None:
    """Test that exceeding MAX_CHUNK_RETRIES raises ProcessingError."""
    payload = b"chunk-content"

    with (
        utils.sharepoint_connector_patches(
            extra_post_side_effects=[utils.mock_upload_url_response()],
        ),
        patch(
            "aws_sharepoint_connector.sharepoint.requests.Session.get",
            return_value=utils.mock_get_next_start_response(0, len(payload)),
        ),
        patch(
            "aws_sharepoint_connector.sharepoint.requests.Session.put",
            side_effect=requests.exceptions.RequestException("network error"),
        ),
    ):
        connector = make_connector()
        connector.update_with_file_path(SP_FILE_PATH)
        connector.set_upload_url()
        with pytest.raises(ProcessingError, match="retries"):
            connector.upload_stream_in_chunks(BytesIO(payload), len(payload))


def test_upload_stream_in_chunks_request_exception_resumes_from_new_position() -> None:
    """Test chunk upload resumes from server-reported position after Exception."""
    payload = b"0123456789abcdef"  # 16 bytes
    file_size = len(payload)
    resume_pos = 5

    with (
        utils.sharepoint_connector_patches(
            extra_post_side_effects=[utils.mock_upload_url_response()],
            extra_get_side_effects=[
                utils.mock_verify_uploaded_file_response(200, SP_FILE_NAME, file_size),
            ],
        ),
        patch(
            "aws_sharepoint_connector.sharepoint.requests.Session.get",
            side_effect=[
                utils.mock_get_next_start_response(0, file_size),
                utils.mock_get_next_start_response(resume_pos, file_size),
            ],
        ),
        patch(
            "aws_sharepoint_connector.sharepoint.requests.Session.put",
            side_effect=[
                requests.exceptions.RequestException("network error"),
                utils.mock_session_put_response(200),
            ],
        ) as mock_put,
    ):
        connector = make_connector()
        connector.update_with_file_path(SP_FILE_PATH)
        connector.set_upload_url()
        connector.upload_stream_in_chunks(BytesIO(payload), file_size)

    assert mock_put.call_count == 2
    # Second put starts from resume_pos, so only the remaining bytes are sent
    assert len(mock_put.call_args_list[1][1]["data"]) == file_size - resume_pos


def test_upload_stream_in_chunks_transient_error_exceeds_retries_raises() -> None:
    """Test that a 5xx response exceeding MAX_CHUNK_RETRIES raises ProcessingError."""
    payload = b"chunk-content"
    file_size = len(payload)
    # MAX_CHUNK_RETRIES=5: 6 puts all fail; 6 Session.get calls (1 initial + 5 resumes)
    session_get_responses = [utils.mock_get_next_start_response(0, file_size)] * 6
    session_put_responses = [utils.mock_session_put_response(503)] * 6

    with (
        utils.sharepoint_connector_patches(
            extra_post_side_effects=[utils.mock_upload_url_response()],
        ),
        patch(
            "aws_sharepoint_connector.sharepoint.requests.Session.get",
            side_effect=session_get_responses,
        ),
        patch(
            "aws_sharepoint_connector.sharepoint.requests.Session.put",
            side_effect=session_put_responses,
        ),
    ):
        connector = make_connector()
        connector.update_with_file_path(SP_FILE_PATH)
        connector.set_upload_url()
        with pytest.raises(ProcessingError, match="retries"):
            connector.upload_stream_in_chunks(BytesIO(payload), file_size)


def test_upload_stream_in_chunks_transient_error_resumes_from_new_position() -> None:
    """Test chunk upload resumes from server-reported position after a 5xx response."""
    payload = b"0123456789abcdef"  # 16 bytes
    file_size = len(payload)
    resume_pos = 5

    with (
        utils.sharepoint_connector_patches(
            extra_post_side_effects=[utils.mock_upload_url_response()],
            extra_get_side_effects=[
                utils.mock_verify_uploaded_file_response(200, SP_FILE_NAME, file_size),
            ],
        ),
        patch(
            "aws_sharepoint_connector.sharepoint.requests.Session.get",
            side_effect=[
                utils.mock_get_next_start_response(0, file_size),
                utils.mock_get_next_start_response(resume_pos, file_size),
            ],
        ),
        patch(
            "aws_sharepoint_connector.sharepoint.requests.Session.put",
            side_effect=[
                utils.mock_session_put_response(503),
                utils.mock_session_put_response(200),
            ],
        ) as mock_put,
    ):
        connector = make_connector()
        connector.update_with_file_path(SP_FILE_PATH)
        connector.set_upload_url()
        connector.upload_stream_in_chunks(BytesIO(payload), file_size)

    assert mock_put.call_count == 2
    assert len(mock_put.call_args_list[1][1]["data"]) == file_size - resume_pos


def test_archive_file_success() -> None:
    """archive_file uploads a copy, verifies it, then deletes the source file."""
    payload = b"archived-content"
    connector = make_connector()
    connector.update_with_file_path(SP_FILE_PATH)
    connector.set_archive_url("archive/reports/2026/")

    with (
        patch.object(
            SharePointConnector,
            "fetch_file",
            return_value=payload,
        ) as mock_fetch,
        patch(
            "aws_sharepoint_connector.sharepoint.requests.put",
            return_value=utils.build_response(status_code=201),
        ) as mock_put,
        patch.object(SharePointConnector, "verify_uploaded_file") as mock_verify,
        patch.object(SharePointConnector, "delete_file") as mock_delete,
    ):
        connector.archive_file(content_size=len(payload))

    mock_fetch.assert_called_once_with()
    assert mock_put.call_count == 1
    assert mock_put.call_args[0][0] == connector.archive_url
    assert mock_put.call_args[1]["data"] == payload
    mock_verify.assert_called_once_with(
        expected_size=len(payload), verify_type="archive"
    )
    mock_delete.assert_called_once_with()


def test_archive_file_request_error() -> None:
    """archive_file does not delete source when archive upload request fails."""
    connector = make_connector()
    connector.update_with_file_path(SP_FILE_PATH)
    connector.set_archive_url("archive/reports/2026/")

    with (
        patch.object(
            SharePointConnector,
            "fetch_file",
            return_value=b"content",
        ),
        patch(
            "aws_sharepoint_connector.sharepoint.requests.put",
            side_effect=requests.RequestException("network error"),
        ),
        patch.object(SharePointConnector, "delete_file") as mock_delete,
        pytest.raises(ProcessingError, match="Failed to archive file in SharePoint"),
    ):
        connector.archive_file(content_size=7)

    mock_delete.assert_not_called()


def test_archive_file_upload_error() -> None:
    """archive_file does not delete source when archive upload fails."""
    connector = make_connector()
    connector.update_with_file_path(SP_FILE_PATH)
    connector.set_archive_url("archive/reports/2026/")

    with (
        patch.object(
            SharePointConnector,
            "fetch_file",
            return_value=b"content",
        ),
        patch(
            "aws_sharepoint_connector.sharepoint.requests.put",
            return_value=utils.build_response(status_code=500),
        ),
        patch.object(SharePointConnector, "delete_file") as mock_delete,
        pytest.raises(ProcessingError, match="Failed to archive file in SharePoint"),
    ):
        connector.archive_file(content_size=7)

    mock_delete.assert_not_called()


def test_archive_file_verify_error() -> None:
    """archive_file does not delete source when archive verification fails."""
    connector = make_connector()
    connector.update_with_file_path(SP_FILE_PATH)
    connector.set_archive_url("archive/reports/2026/")

    with (
        patch.object(
            SharePointConnector,
            "fetch_file",
            return_value=b"content",
        ),
        patch(
            "aws_sharepoint_connector.sharepoint.requests.put",
            return_value=utils.build_response(status_code=201),
        ),
        patch.object(
            SharePointConnector,
            "verify_uploaded_file",
            side_effect=FileSizeMismatchError("Verification failed"),
        ),
        patch.object(SharePointConnector, "delete_file") as mock_delete,
        pytest.raises(FileSizeMismatchError, match="Verification failed"),
    ):
        connector.archive_file(content_size=7)

    mock_delete.assert_not_called()


def test_delete_file_success() -> None:
    """delete_file sends a DELETE request to the expected SharePoint URL."""
    connector = make_connector()
    connector.update_with_file_path(SP_FILE_PATH)
    expected_url = (
        "https://graph.microsoft.com/v1.0/drives/fake-drive-id"
        "/root:/reports/2026/file1.csv:?$select=name,file"
    )

    with patch(
        "aws_sharepoint_connector.sharepoint.requests.delete",
        return_value=utils.build_response(status_code=204),
    ) as mock_delete:
        connector.delete_file()

    assert mock_delete.call_count == 1
    assert mock_delete.call_args[0][0] == expected_url
    assert mock_delete.call_args[1]["headers"] == {
        "Authorization": "Bearer fake-token",
        "Accept": "application/json",
    }


def test_delete_file_not_found() -> None:
    """delete_file raises ObjectNotFoundError when SharePoint returns 404."""
    connector = make_connector()
    connector.update_with_file_path(SP_FILE_PATH)

    with (
        patch(
            "aws_sharepoint_connector.sharepoint.requests.delete",
            return_value=utils.build_response(status_code=404),
        ),
        pytest.raises(
            ObjectNotFoundError, match="File not found in SharePoint for deletion"
        ),
    ):
        connector.delete_file()


def test_delete_file_request_error() -> None:
    """delete_file raises ProcessingError when the DELETE request fails."""
    connector = make_connector()
    connector.update_with_file_path(SP_FILE_PATH)

    with (
        patch(
            "aws_sharepoint_connector.sharepoint.requests.delete",
            side_effect=requests.RequestException("network error"),
        ),
        pytest.raises(ProcessingError, match="Failed to delete file from SharePoint"),
    ):
        connector.delete_file()
