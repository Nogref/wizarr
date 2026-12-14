"""Invites tied to an existing member.

An invite's ``link_user`` is a Wizarr user row of the member:

* A Jellyfin account (made by an admin or a migration tool) on one of the
  invite's servers: on signup Wizarr renames that account to the member's
  username, so its watch history stays.
* A Plex account: the invite is for a Plex member who gets Jellyfin and/or
  Audiobookshelf. Their Plex username is filled in and locked, so the new
  accounts (and Authentik login) have the same name, and watch-sync tools
  such as JellyPlex-Watched match the accounts without a user mapping.
* Any account of a member who already has an Authentik login: the invite
  adds servers to that login.

When the member already has an Authentik login, every kind reuses it, and
the login's username wins over the Plex username (see ``logins.py``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import and_, func, or_
from werkzeug.datastructures import MultiDict

from app.extensions import db
from app.models import AuthentikConfiguration, Invitation, MediaServer, User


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
    # Servers the admin chose that this invite leaves out, with the reason
    note: str = ""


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


def locked_username(invitation: Invitation | None) -> str | None:
    """The username an invitee must use, or None when they choose it.

    The name of the member's existing Authentik login, else their Plex
    username.
    """
    from .logins import signup_plan

    return signup_plan(invitation).username


def _jellyfin_names(jellyfin_server_id: int | None):
    """Lower-case usernames on this Jellyfin server, or on all of them."""
    names = db.session.query(func.lower(User.username)).join(
        MediaServer, User.server_id == MediaServer.id
    )
    if jellyfin_server_id is None:
        return names.filter(MediaServer.server_type == "jellyfin")
    return names.filter(User.server_id == jellyfin_server_id)


def plex_members_to_invite(
    plex_server_id: int | None = None, jellyfin_server_id: int | None = None
) -> list[User]:
    """Plex members who have no Jellyfin account and no open invite yet.

    A member has a Jellyfin account when a Jellyfin user with the same name
    (any letter case) exists, on ``jellyfin_server_id`` or on any Jellyfin
    server when it is None. The name is the member's Authentik login name if
    they have a login, else their Plex username. Admins and accounts without
    a username are left out.
    """
    from .logins import LoginFinder

    jellyfin_names = _jellyfin_names(jellyfin_server_id)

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
    members = query.all()
    if not members or AuthentikConfiguration.active() is None:
        return members
    # A member whose login has another name may have Jellyfin under that name
    taken = {name for (name,) in jellyfin_names.all()}
    finder = LoginFinder()
    return [
        m
        for m in members
        if (login := finder.find(m).login) is None
        or login.username.lower() not in taken
    ]


def plex_members_for_invites() -> list[User]:
    """Plex members an invite can be tied to: no open invite yet.

    Unlike ``plex_members_to_invite`` this keeps members who have Jellyfin,
    because an invite may add another server such as Audiobookshelf. The
    invite's own checks refuse a server where the member has an account.
    """
    return (
        User.query.join(MediaServer, User.server_id == MediaServer.id)
        .filter(
            MediaServer.server_type == "plex",
            or_(User.is_admin.is_(False), User.is_admin.is_(None)),
            User.username.isnot(None),
            User.username != "",
            User.id.notin_(_pending_links()),
        )
        .order_by(MediaServer.name, func.lower(User.username))
        .all()
    )


@dataclass
class LoginMember:
    """A person with an Authentik login, as one choice in the invite dialog."""

    account: User  # the first account Wizarr made for the login
    username: str
    server_names: list[str]


def login_members() -> list[LoginMember]:
    """Everyone with an Authentik login that has no open invite yet."""
    rows = User.query.filter(User.authentik_user_pk.isnot(None)).order_by(User.id).all()
    pending_pks = {
        u.authentik_user_pk
        for u in User.query.filter(User.id.in_(_pending_links())).all()
        if u.authentik_user_pk
    }
    by_pk: dict[int, list[User]] = {}
    for row in rows:
        if row.authentik_user_pk not in pending_pks:
            by_pk.setdefault(row.authentik_user_pk, []).append(row)
    members = [
        LoginMember(
            account=accounts[0],
            username=accounts[0].username,
            server_names=sorted({a.server.name for a in accounts if a.server}),
        )
        for accounts in by_pk.values()
    ]
    return sorted(members, key=lambda m: m.username.lower())


def member_logins(members: list[User]) -> dict:
    """The Authentik login match of each member, by user id."""
    from .logins import LoginFinder

    if not members or AuthentikConfiguration.active() is None:
        return {}
    finder = LoginFinder()
    return {m.id: finder.find(m) for m in members}


def _has_account_on(member: User, server: MediaServer, finder) -> bool:
    """True when the member has an account on ``server`` already.

    That is an account with the name the invite would use (their login's
    name, else their Plex name), or one that shares their Authentik login.
    """
    login = finder.find(member).login if finder is not None else None
    name = (login.username if login else member.username or "").lower()
    same_person = [func.lower(User.username) == name]
    if login is not None:
        same_person.append(User.authentik_user_pk == login.pk)
    return (
        User.query.filter(User.server_id == server.id, or_(*same_person)).first()
        is not None
    )


def create_plex_member_invites(
    member_ids: list[int],
    jellyfin_server: MediaServer,
    expires: str = "month",
    wizard_bundle_id: int | None = None,
    audiobookshelf_server: MediaServer | None = None,
) -> tuple[list[BulkInvite], list[str]]:
    """Make one invite for each chosen Plex member.

    Each invite is for the Jellyfin server and, when one is given, the
    Audiobookshelf server too; a member who has an Audiobookshelf account
    already gets a Jellyfin-only invite, with a note. Each invite is
    single-use, locks the member's name (their login's, else their Plex
    username), uses the chosen wizard bundle (None: the default wizard), and
    creates or reuses an Authentik login when Authentik is turned on.
    Members who meanwhile got a Jellyfin account or an invite are skipped.
    Returns the invites and a message for each skipped member.
    """
    from .logins import LoginFinder

    eligible = {
        member.id: member
        for member in plex_members_to_invite(jellyfin_server_id=jellyfin_server.id)
    }
    finder = LoginFinder() if AuthentikConfiguration.active() else None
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
        server_ids = [jellyfin_server.id]
        note = ""
        if audiobookshelf_server is not None:
            if _has_account_on(member, audiobookshelf_server, finder):
                note = f"already on {audiobookshelf_server.name}"
            else:
                server_ids.append(audiobookshelf_server.id)
        try:
            invite = _create(server_ids, member, expires, wizard_bundle_id)
        except ValueError as exc:
            db.session.rollback()
            skipped.append(f"{member.username}: {exc}")
            continue
        invite.note = note
        made.append(invite)
    return made, skipped


def link_member_identity(invitation: Invitation, username: str) -> None:
    """Show the member's accounts and the new ones as one person in Wizarr.

    Links the linked member, the accounts this invite made for ``username``,
    and every account that shares their Authentik login.
    """
    from app.services.identity_linking import link_user_accounts

    new_users = User.query.filter(
        User.code == invitation.code,
        func.lower(User.username) == username.lower(),
    ).all()
    if not new_users:
        return
    ids = {u.id for u in new_users}
    link_id = getattr(invitation, "link_user_id", None)
    if isinstance(link_id, int) and db.session.get(User, link_id) is not None:
        ids.add(link_id)
    pks = {u.authentik_user_pk for u in new_users if u.authentik_user_pk}
    if pks:
        ids |= {u.id for u in User.query.filter(User.authentik_user_pk.in_(pks)).all()}
    if len(ids) > 1:
        link_user_accounts(sorted(ids))
