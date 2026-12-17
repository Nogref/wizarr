"""Names for Plex members (fork).

Plex has two names per person: the plex.tv **username** (unique, no spaces)
and the **title** shown in Plex (a display name such as "Owen Hendricks").
Managed Home users have only a title.

Wizarr stores the username, falling back to the title, because other tools
(Jellyfin watch-sync tools, Authentik logins made from Plex invites) match
people by that name. A display name with a space makes a bad login name.
"""

from __future__ import annotations

import re

_NOT_ALLOWED = re.compile(r"[^\w.-]+")
_DOTS = re.compile(r"\.{2,}")


def plex_member_name(plex_user, fallback: str | None = None) -> str | None:
    """The plex.tv username of a Plex user, or its title when it has none.

    Only real, non-empty strings count, so objects that answer any
    attribute (mocks, partial API objects) fall through to the next choice.
    """
    for attr in ("username", "title"):
        value = getattr(plex_user, attr, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return fallback


def login_safe_name(name: str | None) -> str | None:
    """Turn a member name into a name that works as a login.

    Spaces become dots and other characters that logins don't allow are
    dropped: "Owen Hendricks" -> "Owen.Hendricks". A plex.tv username
    comes through unchanged. Returns None when nothing usable is left.
    """
    if not name:
        return None
    safe = _NOT_ALLOWED.sub(".", name.strip())
    safe = _DOTS.sub(".", safe).strip(".")
    return safe or None
