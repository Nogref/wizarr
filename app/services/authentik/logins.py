"""One Authentik login per person.

Wizarr makes an Authentik login when someone signs up with an invite. A
member who already has one (for example from an Audiobookshelf invite) must
not get a second login when a later invite adds Jellyfin, or the other way
round. So an invite tied to an existing member reuses the member's login:

* the new accounts take the login's username, even when it differs from the
  member's Plex username (Jellyfin's LDAP sign-in needs the same name);
* the invite page asks for no password when every new account signs in
  through Authentik (Jellyfin with the LDAP switch on, Audiobookshelf with
  OpenID): the member keeps the password they have, and nobody holding the
  link can change it. A server with accounts of its own (Aurral, Navidrome,
  or Jellyfin with the LDAP switch off) needs a password that the member
  knows, so then the page asks for one, for the new accounts alone; the
  Authentik login keeps its password.

The login of a member is found from Wizarr's own rows. The rules below are
tried in order, and the first that finds exactly one login wins:

1. ``account``: the member's account itself has the login;
2. ``linked``: an account linked to the member as the same person;
3. ``email``: an account with the same email address;
4. ``username``: an account with the same username (any letter case).

A rule that finds two different logins stops the search with no match, so
nothing is reused by guesswork; link the right accounts as one person on the
Users page to settle it (rule 2 then decides).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.models import AuthentikConfiguration, User
from app.services.media.client_base import EMAIL_RE

if TYPE_CHECKING:
    from app.models import Invitation

_PLACEHOLDER_EMAILS = frozenset({"", "empty", "none"})


def _email(user: User) -> str | None:
    """The user's email in lower case, or None for a placeholder."""
    email = (user.email or "").strip()
    if email.lower() in _PLACEHOLDER_EMAILS or not EMAIL_RE.fullmatch(email):
        return None
    return email.lower()


@dataclass(frozen=True)
class ExistingLogin:
    pk: int
    username: str
    email: str
    matched_by: str  # "account", "linked", "email" or "username"


@dataclass(frozen=True)
class LoginMatch:
    login: ExistingLogin | None = None
    ambiguous: bool = False


class LoginFinder:
    """Finds members' logins. Reads the accounts with a login one time."""

    def __init__(self) -> None:
        self._rows = User.query.filter(User.authentik_user_pk.isnot(None)).all()

    def _login(self, pk: int, reason: str) -> ExistingLogin:
        rows = sorted(
            (u for u in self._rows if u.authentik_user_pk == pk), key=lambda u: u.id
        )
        email = next((e for u in rows if (e := _email(u))), "")
        return ExistingLogin(
            pk=pk, username=rows[0].username, email=email, matched_by=reason
        )

    def find(self, member: User) -> LoginMatch:
        email = _email(member)
        name = (member.username or "").lower()
        rules = (
            ("account", lambda u: u.id == member.id),
            (
                "linked",
                lambda u: (
                    member.identity_id is not None
                    and u.identity_id == member.identity_id
                ),
            ),
            ("email", lambda u: email is not None and _email(u) == email),
            ("username", lambda u: bool(name) and (u.username or "").lower() == name),
        )
        for reason, matches in rules:
            pks = {u.authentik_user_pk for u in self._rows if matches(u)}
            if len(pks) == 1:
                return LoginMatch(self._login(pks.pop(), reason))
            if pks:
                return LoginMatch(ambiguous=True)
        return LoginMatch()


def login_of(member: User | None) -> ExistingLogin | None:
    """The member's login, or None (no login, unclear, or Authentik off)."""
    if member is None or AuthentikConfiguration.active() is None:
        return None
    return LoginFinder().find(member).login


@dataclass(frozen=True)
class SignupPlan:
    """What the invite page of an invite asks for."""

    member: User | None = None
    login: ExistingLogin | None = None
    # The username the invitee must use, or None when they choose it
    username: str | None = None
    needs_password: bool = True

    @property
    def hides_credentials(self) -> bool:
        """True when the page shows no email and password fields."""
        return self.login is not None and not self.needs_password


def signs_in_through_authentik(server, config: AuthentikConfiguration) -> bool:
    """True when the server's accounts sign in with the Authentik login."""
    if server.server_type == "audiobookshelf":
        return True  # OpenID sign-in, which matches the account by username
    return server.server_type == "jellyfin" and bool(config.jellyfin_ldap_login)


def signup_plan(invitation: Invitation | None) -> SignupPlan:
    """Plan the signup of an invite, from its linked member (if any)."""
    from app.extensions import db

    link_id = getattr(invitation, "link_user_id", None)
    member = db.session.get(User, link_id) if isinstance(link_id, int) else None
    if member is None or member.server is None:
        return SignupPlan()

    login = login_of(member)
    config = AuthentikConfiguration.active()
    if login is not None and config is not None:
        servers = list(getattr(invitation, "servers", []) or [])
        return SignupPlan(
            member=member,
            login=login,
            username=login.username,
            needs_password=not all(
                signs_in_through_authentik(s, config) for s in servers
            ),
        )
    # A Plex member without a login chooses their own username. The invite
    # links the new accounts to the Plex account as one person, so watch-sync
    # mappings can be made from that link instead of from matching names.
    return SignupPlan(member=member)
