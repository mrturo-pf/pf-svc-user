"""Focused unit tests for user-service request helpers."""

import pytest
from fastapi import HTTPException

from user_service.api import _user_id_header


def test_user_id_header_accepts_positive_context() -> None:
    """Trusted proxy context must contain a positive local user ID."""
    assert _user_id_header(42) == 42


@pytest.mark.parametrize("value", [None, 0, -1])
def test_user_id_header_rejects_missing_or_invalid_context(value: int | None) -> None:
    """Missing or invalid trusted context fails with a stable HTTP error."""
    with pytest.raises(HTTPException) as error:
        _user_id_header(value)

    assert error.value.status_code == 401
    assert error.value.detail == "USER_CONTEXT_REQUIRED"
