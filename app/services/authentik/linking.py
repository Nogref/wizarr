"""Invites that hand an existing Jellyfin account to its owner.

Used for the move to Authentik: Plex2Jellyfin (or an admin) made Jellyfin
accounts with the members' watch history. Each member gets an invite linked
to their account. On signup Wizarr makes their Authentik login and renames
the old account to the username they chose.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import or_
from werkzeug.datastructures import MultiDict

from app.extensions import db
from app.models import Invitation, MediaServer, User


def linkable_jellyfin_accounts(server_id: int | None = None) -> list[User]:
    """Jellyfin accounts that can still be handed over with an invite.

    Leaves out admins, accounts that already have an Authentik login, and
    accounts that an unused invite already hands over.
    """
    pending = db.session.query(Invitation.link_user_id).filter(
        Invitation.link_user_id.isnot(None), Invitation.used.is_(False)
    )
    query = (
        User.query.join(MediaServer, User.server_id == MediaServer.id)
        .filter(
            MediaServer.server_type == "jellyfin",
            User.authentik_user_pk.is_(None),
            or_(User.is_admin.is_(False), User.is_admin.is_(None)),
            User.id.notin_(pending),
        )
        .order_by(MediaServer.name, User.username)
    )
    if server_id is not None:
        query = query.filter(User.server_id == server_id)
    return query.all()


def pending_linked_invites() -> list[Invitation]:
    """Unused invites that hand over an existing account, newest first."""
    return (
        Invitation.query.filter(
            Invitation.link_user_id.isnot(None), Invitation.used.is_(False)
        )
        .order_by(Invitation.created.desc())
        .all()
    )


@dataclass
class BulkInvite:
    username: str
    code: str


def create_linked_invites(
    server: MediaServer, expires: str = "month"
) -> list[BulkInvite]:
    """Make one linked invite for every linkable account on this server.

    Each invite creates an Authentik login, is single-use and keeps the
    member's current library access.
    """
    from app.services.invites import create_invite

    made: list[BulkInvite] = []
    for account in linkable_jellyfin_accounts(server.id):
        invite = create_invite(
            MultiDict(
                {
                    "server_ids": str(server.id),
                    "expires": expires,
                    "create_authentik_user": "true",
                    "link_user_id": str(account.id),
                }
            )
        )
        made.append(BulkInvite(username=account.username, code=invite.code))
    return made
