"""Authentik logins made in the password step of a mixed Plex + Jellyfin invite.

The username and email come from the invitee's Plex account.
"""

from unittest.mock import patch

import tests.test_authentik_integration as authentik_tests
import tests.test_invite_password_step as plex_step_tests
from app.extensions import db
from app.models import User

# Fixtures shared with those test modules
ak_config = authentik_tests.ak_config
authentik = authentik_tests.authentik
fake_plex = plex_step_tests.fake_plex
media_client = plex_step_tests.media_client

PASSWORD = plex_step_tests.PASSWORD
_mixed_invite = plex_step_tests._mixed_invite
_plex_step = plex_step_tests._plex_step


def _with_authentik(invitation):
    invitation.create_authentik_user = True
    db.session.commit()
    return invitation


def test_password_step_creates_the_authentik_user(
    client, session, fake_plex, media_client, ak_config, authentik
):
    _with_authentik(_mixed_invite(session, "AKPLEX1"))
    _plex_step(client, "AKPLEX1")

    response = client.post("/j/AKPLEX1/password", data=PASSWORD)

    assert response.status_code == 302
    ak_user = authentik.user_named("alice")
    assert ak_user["email"] == "alice@example.com"
    assert authentik.passwords[ak_user["pk"]] == PASSWORD["password"]
    jellyfin_user = User.query.filter_by(token="uid-alice").one()
    assert jellyfin_user.authentik_user_pk == ak_user["pk"]


def test_password_step_refuses_a_taken_authentik_name(
    client, session, fake_plex, media_client, ak_config, authentik
):
    authentik.add_user("alice")
    _with_authentik(_mixed_invite(session, "AKPLEX2"))
    _plex_step(client, "AKPLEX2")

    response = client.post("/j/AKPLEX2/password", data=PASSWORD)

    assert response.status_code == 200
    assert b"already used by another account" in response.data
    assert media_client.created == []


def test_failed_server_removes_the_authentik_user_and_a_retry_works(
    client, session, fake_plex, media_client, ak_config, authentik
):
    _with_authentik(_mixed_invite(session, "AKPLEX3"))
    _plex_step(client, "AKPLEX3")

    with patch.object(media_client, "create_user", side_effect=RuntimeError("down")):
        assert client.post("/j/AKPLEX3/password", data=PASSWORD).status_code == 200
    assert authentik.users == {}

    assert client.post("/j/AKPLEX3/password", data=PASSWORD).status_code == 302
    assert authentik.user_named("alice") is not None
