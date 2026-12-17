"""Plex members are stored under their plex.tv username (fork).

A display name like "Owen Hendricks" used to become the locked Authentik
login of a Plex member invite, space included. Other tools (Jellyfin watch
sync) also match people by the plex.tv username, so Wizarr stores that.
"""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import tests.test_authentik_integration as ak
from app.extensions import db
from app.models import User
from app.services.media.plex import PlexClient
from app.services.media.plex_names import login_safe_name, plex_member_name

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


# ─── login_safe_name ────────────────────────────────────────────────────────


def test_login_safe_name_keeps_plex_usernames():
    for name in ("owenhendricks951", "Joshua.Haynes", "CW3.", "eakr505"):
        assert login_safe_name(name) == name.strip(".")


def test_login_safe_name_replaces_spaces_and_symbols():
    assert login_safe_name("Owen Hendricks") == "Owen.Hendricks"
    assert login_safe_name("  Mary  Jane  ") == "Mary.Jane"
    assert login_safe_name("Dad's Account!") == "Dad.s.Account"
    assert login_safe_name("!!!") is None
    assert login_safe_name("") is None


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


# ─── Plex member invite locks a clean login name ────────────────────────────


def test_managed_plex_member_with_spaced_name_gets_a_clean_login(
    client, ak_config, authentik, jellyfin, jf_server, plex_server
):
    member = _plex_member(plex_server, "Owen Hendricks")
    invite = _invite(
        jf_server, create_authentik_user="true", link_user_id=str(member.id)
    )

    page = client.get(f"/j/{invite.code}")
    assert b'value="Owen.Hendricks"' in page.data

    response = _sign_up(client, invite.code, "whatever")

    assert response.status_code == 302
    assert authentik.user_named("Owen.Hendricks") is not None
    assert authentik.user_named("Owen Hendricks") is None
    assert [u["Name"] for u in jellyfin.users.values()] == ["Owen.Hendricks"]
    jf_user = User.query.filter_by(server_id=jf_server.id).one()
    assert jf_user.username == "Owen.Hendricks"
    db.session.refresh(member)
    assert member.identity_id is not None
