"""A small client for the Authentik API (v3).

Wizarr uses it to create the login of an invitee, put it in groups, and turn
it off or on again. The token is an Authentik API token of a service account
with permission to view, add and change users and to add users to groups.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import requests

from app.services import outbound

if TYPE_CHECKING:
    from app.models import AuthentikConfiguration

logger = logging.getLogger(__name__)

TIMEOUT = 15
# Authentik caps page_size; 100 groups per page is plenty for a home server.
PAGE_SIZE = 100


class AuthentikError(Exception):
    """Authentik refused a request, or could not be reached.

    ``str(error)`` is a short message for the admin. ``field_errors`` holds
    Authentik's per-field messages, for example ``{"username": [...]}``.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        field_errors: dict[str, list[str]] | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.field_errors = field_errors or {}


def _error_from_response(response: requests.Response, action: str) -> AuthentikError:
    """Turn an Authentik error answer into an AuthentikError."""
    field_errors: dict[str, list[str]] = {}
    detail = ""
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        if isinstance(body.get("detail"), str):
            detail = body["detail"]
        for key, value in body.items():
            if key == "detail":
                continue
            if isinstance(value, list):
                field_errors[key] = [str(v) for v in value]
            elif isinstance(value, str):
                field_errors[key] = [value]
    parts = [detail] if detail else []
    parts += [f"{key}: {' '.join(msgs)}" for key, msgs in field_errors.items()]
    reason = "; ".join(parts) or response.reason or "no details"
    return AuthentikError(
        f"Authentik could not {action} (HTTP {response.status_code}): {reason}",
        status=response.status_code,
        field_errors=field_errors,
    )


class AuthentikClient:
    def __init__(
        self,
        url: str,
        token: str,
        *,
        verify_cert: bool = True,
        session: requests.Session | None = None,
    ):
        self.base = url.rstrip("/")
        if self.base.endswith("/api/v3"):
            self.base = self.base[: -len("/api/v3")]
        self.token = token
        self.verify = verify_cert
        self._session = session

    @classmethod
    def from_config(cls, config: AuthentikConfiguration) -> AuthentikClient:
        from app.services.ldap.encryption import decrypt_credential

        return cls(
            config.url,
            decrypt_credential(config.api_token_encrypted or ""),
            verify_cert=config.verify_cert,
        )

    # ── HTTP ────────────────────────────────────────────────────────────────

    def _request(
        self, method: str, path: str, action: str, **kwargs: Any
    ) -> requests.Response:
        url = f"{self.base}/api/v3{path}"
        if problem := outbound.url_error(url):
            raise AuthentikError(problem)
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
        }
        session = self._session or outbound.guarded_session()
        try:
            response = session.request(
                method,
                url,
                headers=headers,
                timeout=TIMEOUT,
                verify=self.verify,
                **kwargs,
            )
        except requests.exceptions.SSLError as exc:
            raise AuthentikError(
                "Authentik's certificate could not be verified. Check the URL, "
                "or turn off certificate checks for a self-signed certificate."
            ) from exc
        except requests.RequestException as exc:
            raise AuthentikError(
                f"Cannot reach Authentik at {self.base}: {exc}"
            ) from exc
        finally:
            if self._session is None:
                session.close()
        if response.status_code >= 400:
            raise _error_from_response(response, action)
        return response

    # ── Reads ───────────────────────────────────────────────────────────────

    def check_connection(self) -> tuple[bool, str]:
        """Check the URL and token. Returns (ok, message for the admin)."""
        try:
            me = self._request("GET", "/core/users/me/", "check the token").json()
        except AuthentikError as exc:
            if exc.status in (401, 403):
                return False, "Authentik rejected the API token."
            return False, str(exc)
        except ValueError:
            return False, "That URL answered, but not like Authentik's API."
        username = (me.get("user") or {}).get("username", "?")
        return True, f"Connected to Authentik as {username}."

    def list_groups(self) -> list[dict[str, str]]:
        """All groups as ``{"pk": ..., "name": ...}``, sorted by name."""
        groups: list[dict[str, str]] = []
        page = 1
        while True:
            body = self._request(
                "GET",
                "/core/groups/",
                "list groups",
                params={
                    "page": page,
                    "page_size": PAGE_SIZE,
                    "include_users": "false",
                    "ordering": "name",
                },
            ).json()
            groups += [
                {"pk": str(g["pk"]), "name": g.get("name", "")}
                for g in body.get("results", [])
            ]
            next_page = (body.get("pagination") or {}).get("next")
            if not next_page or next_page == page:
                break
            page = next_page
        return sorted(groups, key=lambda g: g["name"].lower())

    def get_user(self, user_pk: int) -> dict | None:
        """The user with this pk, or None if Authentik has no such user."""
        try:
            return self._request(
                "GET", f"/core/users/{user_pk}/", "look up a user"
            ).json()
        except AuthentikError as exc:
            if exc.status == 404:
                return None
            raise

    def find_user(self, username: str) -> dict | None:
        """The user with exactly this username (any letter case), or None."""
        body = self._request(
            "GET",
            "/core/users/",
            "look up a user",
            params={"username": username, "include_groups": "false"},
        ).json()
        for user in body.get("results", []):
            if str(user.get("username", "")).lower() == username.lower():
                return user
        # Authentik's username filter is exact. Check without letter case too.
        body = self._request(
            "GET",
            "/core/users/",
            "look up a user",
            params={"search": username, "include_groups": "false"},
        ).json()
        for user in body.get("results", []):
            if str(user.get("username", "")).lower() == username.lower():
                return user
        return None

    # ── Writes ──────────────────────────────────────────────────────────────

    def create_user(
        self,
        *,
        username: str,
        email: str,
        name: str = "",
        user_type: str = "external",
        path: str = "users",
        attributes: dict[str, Any] | None = None,
    ) -> int:
        """Create an active user. Returns its pk."""
        body = self._request(
            "POST",
            "/core/users/",
            "create the user",
            json={
                "username": username,
                "name": name or username,
                "email": email,
                "is_active": True,
                "type": user_type,
                "path": path,
                "attributes": attributes or {},
            },
        ).json()
        return int(body["pk"])

    def set_password(self, user_pk: int, password: str) -> None:
        self._request(
            "POST",
            f"/core/users/{user_pk}/set_password/",
            "set the password",
            json={"password": password},
        )

    def add_to_group(self, group_pk: str, user_pk: int) -> None:
        self._request(
            "POST",
            f"/core/groups/{group_pk}/add_user/",
            "add the user to a group",
            json={"pk": user_pk},
        )

    def set_active(self, user_pk: int, active: bool) -> None:
        self._request(
            "PATCH",
            f"/core/users/{user_pk}/",
            "turn the user on" if active else "turn the user off",
            json={"is_active": active},
        )

    def delete_user(self, user_pk: int) -> None:
        try:
            self._request("DELETE", f"/core/users/{user_pk}/", "delete the user")
        except AuthentikError as exc:
            if exc.status != 404:
                raise
