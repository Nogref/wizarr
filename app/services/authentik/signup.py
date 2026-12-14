"""Create an invitee's Authentik login during signup.

The order of a signup with Authentik turned on:

1. ``username_taken()`` refuses a username that Authentik already has.
2. ``create_user()`` makes the Authentik user, sets the password and adds the
   groups. If any step fails, the user is deleted again.
3. Wizarr makes the media server accounts as usual. For an invite linked to
   an existing Jellyfin account, the Jellyfin client renames that account
   instead (see ``JellyfinClient._do_join``).
4. If no media account was made, ``remove_created_user()`` deletes the
   Authentik user, so that the invitee can try again with the same name.
5. ``finish()`` stores the Authentik pk on the new Wizarr users and switches
   their Jellyfin accounts to the Jellyfin LDAP plugin's login.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from sqlalchemy import func

from app.extensions import db
from app.models import AuthentikConfiguration, User

from .client import AuthentikClient, AuthentikError

if TYPE_CHECKING:
    from app.models import Invitation

logger = logging.getLogger(__name__)


class InvitationAuthentikHandler:
    def __init__(self, invitation: Invitation):
        self.invitation = invitation
        self.config = AuthentikConfiguration.active()
        # The pk of the user that create_user() made with this handler.
        self.created_pk: int | None = None

    def should_create_user(self) -> bool:
        return bool(self.config and self.invitation.create_authentik_user)

    def _client(self) -> AuthentikClient:
        assert self.config is not None
        return AuthentikClient.from_config(self.config)

    def username_taken(self, username: str) -> bool:
        """True if Authentik already has a user with this username.

        If Authentik cannot be searched, return False. Then create_user()
        reports the error; it never changes a user that exists, because
        Authentik refuses a second user with the same name.
        """
        try:
            return self._client().find_user(username) is not None
        except AuthentikError:
            logger.exception("Cannot look up Authentik user %r", username)
            return False

    def create_user(self, username: str, email: str, password: str) -> tuple[bool, str]:
        """Create the Authentik user. Returns (ok, details for the admin log)."""
        if not self.should_create_user():
            return False, "Authentik user creation is not enabled"
        if not email:
            return False, "An email address is required for an Authentik user"
        assert self.config is not None

        client = self._client()
        try:
            pk = client.create_user(
                username=username,
                email=email,
                user_type=self.config.user_type or "external",
                path=self.config.user_path or "users",
                attributes={"wizarr_invite": self.invitation.code},
            )
        except AuthentikError as exc:
            return False, str(exc)

        try:
            client.set_password(pk, password)
            for group_pk in self.config.group_pks or []:
                client.add_to_group(str(group_pk), pk)
        except AuthentikError as exc:
            # Half a user is worse than none: remove it, so a retry works.
            try:
                client.delete_user(pk)
            except AuthentikError:
                logger.exception("Could not delete half-made Authentik user %s", pk)
            return False, str(exc)

        self.created_pk = pk
        logger.info(
            "Created Authentik user %s (pk %s) for invitation %s",
            username,
            pk,
            self.invitation.code,
        )
        return True, str(pk)

    def remove_created_user(self) -> bool:
        """Delete the user that create_user() made with this handler.

        It never deletes another user. Returns True when it deleted one.
        """
        if self.created_pk is None or not self.config:
            return False
        try:
            self._client().delete_user(self.created_pk)
        except AuthentikError:
            logger.exception("Could not delete Authentik user %s", self.created_pk)
            return False
        logger.info(
            "Deleted Authentik user %s: the signup for invitation %s failed",
            self.created_pk,
            self.invitation.code,
        )
        self.created_pk = None
        return True

    def finish(self, username: str) -> list[str]:
        """Link the new Wizarr users to the Authentik user.

        Stores the Authentik pk on the users this invitation made for
        ``username`` and switches their Jellyfin accounts to LDAP login.
        Returns warnings for the admin log; the signup has succeeded anyway.
        """
        if self.created_pk is None or not self.config:
            return []
        users = User.query.filter(
            User.code == self.invitation.code,
            func.lower(User.username) == username.lower(),
        ).all()
        warnings: list[str] = []
        for user in users:
            user.authentik_user_pk = self.created_pk
            if (
                self.config.jellyfin_ldap_login
                and user.server
                and user.server.server_type == "jellyfin"
            ):
                try:
                    switch_jellyfin_login(
                        user.server, user.token, self.config.jellyfin_auth_provider
                    )
                except Exception as exc:
                    warnings.append(
                        f"Could not switch Jellyfin user {user.username} on "
                        f"{user.server.name} to LDAP login: {exc}"
                    )
        db.session.commit()
        for warning in warnings:
            logger.warning(warning)
        return warnings


class MissingAuthProviderError(Exception):
    """Jellyfin does not have the auth provider that Wizarr would switch to."""


def jellyfin_auth_providers(client) -> set[str]:
    """The ids of the auth providers this Jellyfin server has turned on.

    Jellyfin answers ``GET /Auth/Providers`` with ``[{"Name", "Id"}]``; the
    id is the provider's full type name, as in a user's policy.
    """
    providers = client.get("/Auth/Providers").json() or []
    return {str(p.get("Id")) for p in providers if isinstance(p, dict)}


def switch_jellyfin_login(server, jellyfin_user_id: str, provider: str) -> None:
    """Make a Jellyfin account log in through the given auth provider.

    Jellyfin signs a user in only through the provider in their policy. If
    that provider is missing (the LDAP plugin is not installed, or is turned
    off), the user cannot sign in at all. So the switch happens only when
    Jellyfin lists the provider; otherwise MissingAuthProviderError is raised
    and the account keeps its Jellyfin password.
    """
    from app.services.media.service import get_client_for_media_server

    client = get_client_for_media_server(server)
    policy = client.get(f"/Users/{jellyfin_user_id}").json().get("Policy", {})
    if policy.get("AuthenticationProviderId") == provider:
        return
    if provider not in jellyfin_auth_providers(client):
        raise MissingAuthProviderError(
            f"Jellyfin has no authentication provider {provider}. Install and "
            "turn on the LDAP-Auth plugin, or change the provider in "
            "Settings → Authentik. The account keeps its Jellyfin password."
        )
    policy["AuthenticationProviderId"] = provider
    client.set_policy(jellyfin_user_id, policy)


def set_authentik_active(user: User, active: bool, *, only_if_last: bool) -> None:
    """Turn the Authentik login of a Wizarr user off or on.

    With ``only_if_last`` the login is turned off only when no other Wizarr
    user (an account on another server) shares it. Errors are logged.
    """
    if not user.authentik_user_pk:
        return
    config = AuthentikConfiguration.active()
    if not config:
        return
    if only_if_last and not active:
        others = User.query.filter(
            User.authentik_user_pk == user.authentik_user_pk,
            User.id != user.id,
            User.is_disabled.is_(False),
        ).count()
        if others:
            return
    try:
        AuthentikClient.from_config(config).set_active(user.authentik_user_pk, active)
        logger.info(
            "Turned Authentik user %s %s",
            user.authentik_user_pk,
            "on" if active else "off",
        )
    except AuthentikError:
        logger.exception(
            "Could not turn Authentik user %s %s",
            user.authentik_user_pk,
            "on" if active else "off",
        )
