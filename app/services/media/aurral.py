"""Aurral: self-hosted music discovery, requests and playback for Lidarr.

Aurral serves the Subsonic API that Navidrome serves (``/rest``), so this
client reuses the Navidrome client for the connection check, the music
folders, now playing and statistics. Aurral's Subsonic API has no user
management, so users go through Aurral's own REST API (``/api/users``).

Both APIs take the same credential: the API key of an Aurral admin (in
Aurral, the admin's account settings). Subsonic calls send it as the
OpenSubsonic ``apiKey`` parameter in a form-encoded POST body (Aurral
supports OpenSubsonic formPost), so the key never sits in a URL that Wizarr
logs. REST calls send it as the ``X-Api-Key`` header.

Accounts that Wizarr makes are local Aurral accounts with the invitee's
password. Aurral keeps that password for Subsonic apps too, so apps such as
Navidrome clients sign in with it. With an Authentik login, the invitee uses
the same password for both.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, or_

from app.extensions import db
from app.models import Invitation, User
from app.services.invites import is_invite_valid

from .client_base import register_media_client
from .navidrome import NavidromeClient

if TYPE_CHECKING:
    from app.services.media.user_details import MediaUserDetails

logger = logging.getLogger(__name__)

SUBSONIC_PARAMS = {"v": "1.16.1", "c": "wizarr", "f": "json"}
_PLACEHOLDER_EMAILS = frozenset({"", "empty", "none"})


class AurralError(Exception):
    """Aurral refused a request; the message is Aurral's own."""


def _error_text(response) -> str:
    try:
        body = response.json()
    except ValueError:
        return f"HTTP {response.status_code}"
    if isinstance(body, dict):
        return str(body.get("error") or body.get("message") or response.status_code)
    return f"HTTP {response.status_code}"


@register_media_client("aurral")
class AurralClient(NavidromeClient):
    """Aurral wrapper: Subsonic API for media, REST API for users."""

    @classmethod
    def check_connection(cls, url: str, token: str) -> tuple[bool, str]:
        from app.services import outbound
        from app.services.servers import ServerResponseError, handle_connection_error

        try:
            if not token:
                raise ValueError("An Aurral admin API key is required")
            base = url.rstrip("/")
            ping = outbound.post(
                f"{base}/rest/ping",
                data={**SUBSONIC_PARAMS, "apiKey": token},
                timeout=10,
            )
            if ping.status_code != 200:
                raise ServerResponseError(ping.status_code, f"{base}/rest/ping")
            reply = ping.json().get("subsonic-response", {})
            if reply.get("status") != "ok":
                code = reply.get("error", {}).get("code")
                raise ValueError(
                    f"Aurral API error (code {code if isinstance(code, int) else '?'})"
                )
            # Listing users needs an admin's key, not just any user's
            users = outbound.get(
                f"{base}/api/users", headers={"X-Api-Key": token}, timeout=10
            )
            if users.status_code == 403:
                raise ValueError("This API key is not an Aurral admin's key")
            if users.status_code != 200:
                raise ServerResponseError(users.status_code, f"{base}/api/users")
            return True, ""
        except Exception as exc:
            return handle_connection_error(exc, "Aurral")

    # ── Subsonic side (inherited calls use these parameters) ───────────

    def _generate_auth_params(self) -> dict[str, str]:
        if not self.token:
            raise ValueError("An Aurral admin API key is required")
        return {**SUBSONIC_PARAMS, "apiKey": self.token}

    def _headers(self) -> dict[str, str]:
        return {"Accept": "application/json", "X-Api-Key": self.token or ""}

    def _subsonic_request(self, endpoint: str, params: dict | None = None) -> dict:
        """POST a Subsonic call with its parameters in the body."""
        data = {**self._generate_auth_params(), **(params or {})}
        response = self.post(f"{self.API_PREFIX}/{endpoint}", data=data)
        reply = response.json().get("subsonic-response", {})
        if reply.get("status") != "ok":
            error = reply.get("error", {})
            raise AurralError(f"Subsonic API error: {error.get('message', 'Unknown')}")
        return reply

    def scan_libraries(
        self, url: str | None = None, token: str | None = None
    ) -> dict[str, str]:
        if url and token:
            temp = AurralClient()
            temp.url = url.rstrip("/")
            temp.token = token
            return {name: lib_id for lib_id, name in temp.libraries().items()}
        return {name: lib_id for lib_id, name in self.libraries().items()}

    # ── Users, through /api/users ──────────────────────────────────────

    def _api(self, method: str, path: str, **kwargs):
        """Call Aurral's REST API; raise AurralError with Aurral's message."""
        from requests import HTTPError

        try:
            return self._request(method, f"/api{path}", **kwargs)
        except HTTPError as exc:
            response = exc.response
            if response is None:
                raise AurralError(str(exc)) from exc
            raise AurralError(_error_text(response)) from exc

    def _remote_users(self) -> list[dict]:
        users = self._api("GET", "/users").json()
        return users if isinstance(users, list) else []

    def _remote_user(self, user_id: str | int) -> dict | None:
        wanted = str(user_id)
        return next(
            (u for u in self._remote_users() if str(u.get("id")) == wanted), None
        )

    def list_users(self) -> list[User]:
        """Read users from Aurral and reflect them locally, matched by id."""
        server_id = getattr(self, "server_id", None)
        if server_id is None:
            return []
        try:
            remote = {str(u["id"]): u for u in self._remote_users() if "id" in u}
        except Exception as exc:
            logger.warning("Aurral: failed to list users – %s", exc)
            return []

        known = User.query.filter(User.server_id == server_id).all()
        if self._skip_prune_on_empty_remote(not remote, known):
            return known

        try:
            users: list[User] = []
            seen: set[str] = set()
            for local in known:
                data = remote.get(str(local.token))
                if data is None or local.token in seen:
                    db.session.delete(local)  # gone from Aurral
                    continue
                seen.add(local.token)
                local.username = data.get("username") or local.username
                users.append(local)
            for user_id, data in remote.items():
                if user_id in seen:
                    continue
                row = User(
                    token=user_id,
                    username=data.get("username", user_id),
                    email="empty",  # Aurral keeps no email addresses
                    code="empty",
                    server_id=server_id,
                )
                db.session.add(row)
                users.append(row)
            for row in users:
                data = remote[str(row.token)]
                row.is_admin = data.get("role") == "admin"
                row.is_disabled = data.get("status", "active") != "active"
                row.allow_downloads = False
                row.allow_live_tv = False
            db.session.commit()
        except Exception as exc:
            logger.error("Aurral: failed to sync users – %s", exc)
            db.session.rollback()
            return []
        return users

    def create_user(
        self,
        username: str,
        password: str,
        email: str = "",  # noqa: ARG002 - Aurral keeps no email addresses
        *,
        is_admin: bool = False,
        allow_downloads: bool = True,  # noqa: ARG002 - set by Aurral's defaults
    ) -> str:
        """Make a local Aurral user and return its id.

        New users get the permissions set under Aurral's default permissions.
        """
        created = self._api(
            "POST",
            "/users",
            json={
                "username": username,
                "password": password,
                "role": "admin" if is_admin else "user",
            },
        ).json()
        return str(created["id"])

    # Wizarr passes the account's token, which for Aurral is the user id. The
    # parameter keeps the Navidrome client's name.
    def update_user(self, username: str, payload: dict[str, Any]):
        user_id = username
        body: dict[str, Any] = {}
        if "is_admin" in payload:
            body["role"] = "admin" if payload["is_admin"] else "user"
        if "status" in payload:
            body["status"] = payload["status"]
        if body:
            self._api("PATCH", f"/users/{user_id}", json=body)

    def _set_status(self, user_id: str, status: str) -> bool:
        try:
            self._api("PATCH", f"/users/{user_id}", json={"status": status})
            return True
        except Exception as exc:
            logger.error(
                "Aurral: could not set user %s to %s – %s", user_id, status, exc
            )
            return False

    def enable_user(self, user_id: str) -> bool:
        return self._set_status(user_id, "active")

    def disable_user(self, user_id: str) -> bool:
        return self._set_status(user_id, "disabled")

    def delete_user(self, username: str):
        self._api("DELETE", f"/users/{username}")  # the Aurral user id

    def get_user(self, username: str):
        details = self.get_user_details(username)  # the Aurral user id
        return {
            "username": details.username,
            "email": details.email,
            "isActive": details.is_enabled,
            "createdAt": None,
            "lastSeen": None,
            "permissions": {"admin": details.is_admin},
        }

    def get_user_details(self, user_identifier: str | int) -> MediaUserDetails:
        from app.services.media.utils import (
            LibraryAccessHelper,
            StandardizedPermissions,
            create_standardized_user_details,
        )

        raw = self._remote_user(user_identifier)
        if raw is None:
            raise AurralError(f"Aurral has no user {user_identifier}")
        permissions = StandardizedPermissions.for_basic_server(
            "aurral", is_admin=raw.get("role") == "admin", allow_downloads=False
        )
        return create_standardized_user_details(
            user_id=str(raw.get("id")),
            username=raw.get("username", ""),
            email=None,
            permissions=permissions,
            library_access=LibraryAccessHelper.create_full_access(),
            created_at=None,
            last_active=None,
            is_enabled=raw.get("status", "active") == "active",
        )

    def statistics(self):
        stats = super().statistics()
        try:
            users = self._remote_users()
            stats.setdefault("user_stats", {})["total_users"] = len(users)
        except Exception as exc:
            logger.warning("Aurral statistics: failed to count users – %s", exc)
        return stats

    def get_user_count(self) -> int:
        if getattr(self, "server_id", None):
            return User.query.filter_by(server_id=self.server_id).count()
        return 0

    # ── Invite signup ──────────────────────────────────────────────────

    def _do_join(
        self,
        username: str,
        password: str,
        confirm: str,
        email: str,
        code: str,
    ):
        """Public invite flow: make the Aurral account and record it."""
        if not 1 <= len(username) <= 50:
            return False, "Username must be 1-50 characters."
        if not 8 <= len(password) <= 128:
            return False, "Password must be 8-128 characters."
        if password != confirm:
            return False, "Passwords do not match."

        ok, msg = is_invite_valid(code)
        if not ok:
            return False, msg

        server_id = getattr(self, "server_id", None)
        if server_id is None:
            return False, "Server configuration error"

        same_person = [func.lower(User.username) == username.strip().lower()]
        if email and email.strip().lower() not in _PLACEHOLDER_EMAILS:
            same_person.append(User.email == email)
        if User.query.filter(User.server_id == server_id, or_(*same_person)).first():
            return False, "User or e-mail already exists."

        try:
            inv = Invitation.query.filter_by(code=code).first()
            user_id = self.create_user(username, password, email)

            from app.services.expiry import calculate_user_expiry

            local = User(
                token=user_id,
                username=username,
                email=email,
                code=code,
                expires=calculate_user_expiry(inv, server_id) if inv else None,
                server_id=server_id,
            )
            db.session.add(local)
            db.session.commit()
            return True, ""
        except AurralError as exc:
            logger.error("Aurral join failed: %s", exc)
            db.session.rollback()
            return False, f"Aurral: {exc}"
        except Exception as exc:
            logger.error("Aurral join failed: %s", exc)
            db.session.rollback()
            return False, "Failed to create user"
