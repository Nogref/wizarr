"""Invites tied to an existing member.

An invite's ``link_user`` is a Wizarr user row on one of two kinds of server:

* A Jellyfin account (made by an admin or a migration tool): on signup
  Wizarr renames that account to the username the member chooses, so its
  watch history stays.
* A Plex account: the invite is for a Plex member who moves to Jellyfin.
  Their Plex username is filled in and locked, so the new Jellyfin (and
  Authentik) account has the same name, and watch-sync tools such as
  JellyPlex-Watched match the two accounts without a user mapping.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import and_, func, or_
from werkzeug.datastructures import MultiDict

from app.extensions import db
from app.models import AuthentikConfiguration, Identity, Invitation, MediaServer, User


def open_invite_clause():
    """An invite that can still be used: not used and not expired.

    An expired invite stays unused in the database until an admin deletes
    it, so ``used`` alone would keep its member blocked for good.
    """
    now = datetime.now(UTC).replace(tzinfo=None)  # stored as naive UTC
    return and_(
        Invitation.used.is_(False),
        or_(Invitation.expires.is_(None), Invitation.expires > now),
    )


def _pending_links():
    return db.session.query(Invitation.link_user_id).filter(
        Invitation.link_user_id.isnot(None), open_invite_clause()
    )


def linkable_jellyfin_accounts(server_id: int | None = None) -> list[User]:
    """Jellyfin accounts that can still be handed over with an invite.

    Leaves out admins, accounts that already have an Authentik login, and
    accounts that an open (unused, unexpired) invite already hands over.
    """
    query = (
        User.query.join(MediaServer, User.server_id == MediaServer.id)
        .filter(
            MediaServer.server_type == "jellyfin",
            User.authentik_user_pk.is_(None),
            or_(User.is_admin.is_(False), User.is_admin.is_(None)),
            User.id.notin_(_pending_links()),
        )
        .order_by(MediaServer.name, User.username)
    )
    if server_id is not None:
        query = query.filter(User.server_id == server_id)
    return query.all()


def pending_linked_invites() -> list[Invitation]:
    """Open invites that hand over an existing account, newest first."""
    return (
        Invitation.query.filter(
            Invitation.link_user_id.isnot(None), open_invite_clause()
        )
        .order_by(Invitation.created.desc())
        .all()
    )


@dataclass
class BulkInvite:
    username: str
    code: str


def _create(
    server_ids: list[int],
    account: User,
    expires: str,
    wizard_bundle_id: int | None = None,
) -> BulkInvite:
    """A single-use invite tied to ``account``, with Authentik if turned on.

    ``wizard_bundle_id`` picks the wizard bundle the invitee sees after
    signup; None keeps Wizarr's default wizard.
    """
    from app.services.invites import create_invite

    form = MultiDict(
        [("server_ids", str(sid)) for sid in server_ids]
        + [("expires", expires), ("link_user_id", str(account.id))]
    )
    if AuthentikConfiguration.active():
        form["create_authentik_user"] = "true"
    if wizard_bundle_id is not None:
        form["wizard_bundle_id"] = str(wizard_bundle_id)
    invite = create_invite(form)
    return BulkInvite(username=account.username, code=invite.code)


def create_linked_invites(
    server: MediaServer, expires: str = "month"
) -> list[BulkInvite]:
    """Make one linked invite for every linkable account on this server.

    Each invite creates an Authentik login, is single-use and keeps the
    member's current library access.
    """
    return [
        _create([server.id], account, expires)
        for account in linkable_jellyfin_accounts(server.id)
    ]


# ── Plex members moving to Jellyfin ─────────────────────────────────────────


def plex_member(invitation: Invitation | None) -> User | None:
    """The Plex account an invite is tied to, if any."""
    link_id = getattr(invitation, "link_user_id", None)
    if not isinstance(link_id, int):
        return None
    linked = db.session.get(User, link_id)
    if linked is None or linked.server is None:
        return None
    return linked if linked.server.server_type == "plex" else None


def locked_username(invitation: Invitation | None) -> str | None:
    """The username an invitee must use: their Plex username, or None."""
    member = plex_member(invitation)
    return member.username if member and member.username else None


def plex_members_to_invite(
    plex_server_id: int | None = None, jellyfin_server_id: int | None = None
) -> list[User]:
    """Plex members who have no Jellyfin account and no open invite yet.

    A member has a Jellyfin account when a Jellyfin user with the same name
    (any letter case) exists, on ``jellyfin_server_id`` or on any Jellyfin
    server when it is None. Admins and accounts without a username are left
    out.
    """
    jellyfin_names = db.session.query(func.lower(User.username)).join(
        MediaServer, User.server_id == MediaServer.id
    )
    if jellyfin_server_id is None:
        jellyfin_names = jellyfin_names.filter(MediaServer.server_type == "jellyfin")
    else:
        jellyfin_names = jellyfin_names.filter(User.server_id == jellyfin_server_id)

    query = (
        User.query.join(MediaServer, User.server_id == MediaServer.id)
        .filter(
            MediaServer.server_type == "plex",
            or_(User.is_admin.is_(False), User.is_admin.is_(None)),
            User.username.isnot(None),
            User.username != "",
            func.lower(User.username).notin_(jellyfin_names),
            User.id.notin_(_pending_links()),
        )
        .order_by(MediaServer.name, func.lower(User.username))
    )
    if plex_server_id is not None:
        query = query.filter(User.server_id == plex_server_id)
    return query.all()


def create_plex_member_invites(
    member_ids: list[int],
    jellyfin_server: MediaServer,
    expires: str = "month",
    wizard_bundle_id: int | None = None,
) -> tuple[list[BulkInvite], list[str]]:
    """Make one Jellyfin invite for each chosen Plex member.

    Each invite is single-use, locks the member's Plex username, uses the
    chosen wizard bundle (None: the default wizard), and creates an
    Authentik login when Authentik is turned on. Members who meanwhile got a
    Jellyfin account or an invite are skipped. Returns the invites and a
    message for each skipped member.
    """
    eligible = {
        member.id: member
        for member in plex_members_to_invite(jellyfin_server_id=jellyfin_server.id)
    }
    made: list[BulkInvite] = []
    skipped: list[str] = []
    for member_id in dict.fromkeys(member_ids):  # keep order, drop repeats
        member = eligible.get(member_id)
        if member is None:
            account = db.session.get(User, member_id)
            name = account.username if account else f"#{member_id}"
            skipped.append(
                f"{name}: already has a Jellyfin account or an unused invite"
            )
            continue
        try:
            made.append(
                _create([jellyfin_server.id], member, expires, wizard_bundle_id)
            )
        except ValueError as exc:
            db.session.rollback()
            skipped.append(f"{member.username}: {exc}")
    return made, skipped


def link_plex_identity(invitation: Invitation, username: str) -> None:
    """Show the new accounts and the Plex account as one person in Wizarr."""
    member = plex_member(invitation)
    if member is None:
        return
    new_users = User.query.filter(
        User.code == invitation.code,
        func.lower(User.username) == username.lower(),
        User.id != member.id,
    ).all()
    if not new_users:
        return
    if member.identity_id is None:
        identity = Identity(
            primary_email=member.email if member.email != "empty" else None,
            primary_username=member.username,
        )
        db.session.add(identity)
        db.session.flush()
        member.identity_id = identity.id
    for user in new_users:
        user.identity_id = member.identity_id
    db.session.commit()
