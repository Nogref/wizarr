"""Names for Plex members (fork).

Plex has two names per person: the plex.tv **username** (unique, no spaces)
and the **title** shown in Plex (a display name such as "Owen Hendricks").
Managed Home users have only a title.

Wizarr stores the username, falling back to the title, because that is the
name other tools (Jellyfin watch-sync tools) know the person by on Plex.
"""

from __future__ import annotations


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
