"""Identity Platform adapter used only by the outbox worker."""

import time

from google.auth import default
from google.auth.transport.requests import AuthorizedSession


class IdentityPlatformClient:
    """Minimal ADC-backed Identity Platform administrative client."""

    def __init__(self, project_id: str) -> None:
        """Initialize an ADC-backed client for one Identity Platform project."""
        credentials, _ = default(
            scopes=["https://www.googleapis.com/auth/identitytoolkit"]
        )
        self._session = AuthorizedSession(credentials)
        self._url = (
            "https://identitytoolkit.googleapis.com/v1/projects/"
            f"{project_id}/accounts:update"
        )

    def disable_user(self, identity_uid: str) -> None:
        """Disable an Identity Platform account by its canonical local ID."""
        response = self._session.post(
            self._url,
            json={"localId": identity_uid, "disableUser": True},
            timeout=30,
        )
        response.raise_for_status()

    def revoke_refresh_tokens(self, identity_uid: str) -> None:
        """Revoke refresh tokens by advancing the account valid-since time."""
        response = self._session.post(
            self._url,
            json={"localId": identity_uid, "validSince": int(time.time())},
            timeout=30,
        )
        response.raise_for_status()
