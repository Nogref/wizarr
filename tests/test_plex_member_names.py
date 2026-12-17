"""Plex members are stored under their plex.tv username (fork).

Wizarr used to store the display name ("Owen Hendricks"). Watch-sync tools
know a Plex user by the plex.tv username, so Wizarr stores that.
"""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import tests.test_authentik_integration as ak
from app.services.media.plex import PlexClient
from app.services.media.plex_names import plex_member_name

ak_config = ak.ak_config
authentik = ak.authentik
jellyfin = ak.jellyfin
jf_server = ak.jf_server
plex_server = ak.plex_server
_invite = ak._invite
_plex_member = ak._plex_member
_sign_up = ak._sign_up

# ─── plex_member_name ───────────────────────────────────────────────────────


def test_member_name_prefers_the_plex_username():
    user = SimpleNamespace(username="owenhendricks951", title="Owen Hendricks")
    assert plex_member_name(user) == "owenhendricks951"


def test_member_name_falls_back_to_the_title_for_managed_users():
    managed = SimpleNamespace(username="", title="Owen")
    assert plex_member_name(managed) == "Owen"


def test_member_name_ignores_values_that_are_not_text():
    # Mocks answer every attribute; only real strings count.
    assert plex_member_name(Mock(title="keep")) == "keep"
    assert plex_member_name(SimpleNamespace(), "Unknown") == "Unknown"


# ─── Plex sync stores the username ──────────────────────────────────────────


def test_plex_sync_stores_the_plex_username(plex_server):
    member = _plex_member(plex_server, "Owen Hendricks")
    plex_user = SimpleNamespace(
        username="owenhendricks951",
        title="Owen Hendricks",
        thumb=None,
        allowSync=False,
        allowChannels=False,
        allowCameraUpload=False,
    )
    client = PlexClient.__new__(PlexClient)

    with patch.object(PlexClient, "_get_user_library_access", return_value=None):
        client._sync_user_permissions(member, plex_user)

    assert member.username == "owenhendricks951"
