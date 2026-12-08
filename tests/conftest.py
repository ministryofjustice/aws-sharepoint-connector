"""Pytest fixtures for testing the AWS SharePoint Connector."""

from __future__ import annotations

from collections.abc import Generator
from typing import TYPE_CHECKING

import boto3
import pytest
from moto import mock_aws

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client


@pytest.fixture(name="s3")
def mock_s3() -> Generator[S3Client]:
    """Return a mocked s3 client."""
    with mock_aws():
        yield boto3.client("s3", region_name="eu-west-2")


@pytest.fixture(name="monkeypatch_session")
def monkeypatch_session() -> Generator[pytest.MonkeyPatch]:
    """Create MonkeyPatch for setting environment variables."""
    m = pytest.MonkeyPatch()
    yield m
    m.undo()


@pytest.fixture(autouse=True)
def set_env_vars(monkeypatch_session: pytest.MonkeyPatch) -> None:
    """Run before all tests to create environment variables."""
    test_env_vars = {
        "SECRET_AZURE_TENANT_ID": "12345678901234567890123456789012",  # nosec: B105
        "SECRET_AZURE_CLIENT_ID": "fake-client-id",  # nosec: B105
        "SECRET_AZURE_CLIENT_SECRET": "fake",  # pragma: allowlist secret nosec: B105
    }

    for key, value in test_env_vars.items():
        monkeypatch_session.setenv(key, value)
