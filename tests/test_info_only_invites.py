"""Information-only invites: the link opens the wizard steps, no signup."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from werkzeug.datastructures import MultiDict

import tests.test_authentik_integration as ak
from app.extensions import db
from app.models import User, WizardBundle
from app.services.invites import create_invite

ak_config = ak.ak_config
authentik = ak.authentik
jellyfin = ak.jellyfin
jf_server = ak.jf_server
plex_server = ak.plex_server

_invite = ak._invite


def test_an_info_only_invite_opens_the_wizard(client, jellyfin, jf_server):
    invite = _invite(jf_server, info_only="true")
    assert invite.info_only is True

    response = client.get(f"/j/{invite.code}")

    assert response.status_code == 302
    location = response.headers["Location"]
    assert "/wizard/" in location and "/j/" not in location
    with client.session_transaction() as session:
        assert session["wizard_access"] == invite.code
    shown = client.get(location, follow_redirects=True)
    assert shown.status_code == 200
    assert shown.request.path != "/wizard/help"  # not the "no access" page

    # Opening it never uses it up
    db.session.refresh(invite)
    assert invite.used is False
    assert client.get(f"/j/{invite.code}").status_code == 302
    assert jellyfin.users == {}
    assert User.query.filter(User.server_id == jf_server.id).count() == 0


def test_an_info_only_invite_opens_its_bundle(client, jellyfin, jf_server):
    bundle = WizardBundle(name="Getting started")
    db.session.add(bundle)
    db.session.commit()
    invite = _invite(jf_server, info_only="true", wizard_bundle_id=str(bundle.id))

    response = client.get(f"/j/{invite.code}")

    assert response.status_code == 302
    assert "/wizard/bundle" in response.headers["Location"]
    with client.session_transaction() as session:
        assert session["wizard_bundle_id"] == bundle.id


def test_an_info_only_invite_makes_no_accounts(client, jellyfin, jf_server):
    invite = _invite(jf_server, info_only="true")

    response = ak._sign_up(client, invite.code, "mallory")

    assert b"This invitation only shows information." in response.data
    assert jellyfin.users == {}
    assert User.query.filter_by(username="mallory").count() == 0


def test_an_info_only_invite_refuses_a_plex_sign_in(client, plex_server):
    invite = _invite(plex_server, info_only="true")

    response = client.post("/join", data={"code": invite.code, "token": "plex-token"})

    assert b"This invitation only shows information." in response.data


def test_an_expired_info_only_invite_stops_working(client, jellyfin, jf_server):
    invite = _invite(jf_server, info_only="true")
    invite.expires = datetime.now(UTC) - timedelta(minutes=1)
    db.session.commit()

    response = client.get(f"/j/{invite.code}")

    assert response.status_code == 200
    with client.session_transaction() as session:
        assert "wizard_access" not in session


def test_info_only_drops_the_account_options(
    ak_config, jellyfin, jf_server, plex_server
):
    member = ak._plex_member(plex_server, "pat")

    invite = create_invite(
        MultiDict(
            [
                ("server_ids", str(jf_server.id)),
                ("expires", "month"),
                ("info_only", "on"),
                ("create_authentik_user", "true"),
                ("create_ldap_user", "true"),
                ("link_user_id", str(member.id)),
            ]
        )
    )

    assert invite.info_only is True
    assert invite.create_authentik_user is False
    assert invite.create_ldap_user is False
    assert invite.link_user_id is None


def test_the_invite_dialog_and_list_show_info_only(admin_client, jf_server):
    page = admin_client.get(
        f"/invite?server_id={jf_server.id}", headers={"HX-Request": "true"}
    ).data
    assert b'name="info_only"' in page

    _invite(jf_server, info_only="true")
    listing = admin_client.post("/invite/table", headers={"HX-Request": "true"})
    assert listing.status_code == 200
    assert b"Information only" in listing.data


def test_the_database_has_the_info_only_column(app):
    from sqlalchemy import inspect

    with app.app_context():
        columns = {c["name"] for c in inspect(db.engine).get_columns("invitation")}
    assert "info_only" in columns


def test_an_info_only_invite_shows_the_servers_steps(client, jellyfin, jf_server):
    from app.models import WizardStep

    WizardStep.query.filter_by(server_type="jellyfin").delete()
    db.session.add(
        WizardStep(
            server_type="jellyfin",
            category="post_invite",
            position=0,
            title="Sign in",
            markdown="# Sign in with your Authentik login",
        )
    )
    db.session.commit()
    invite = _invite(jf_server, info_only="true")

    shown = client.get(f"/j/{invite.code}", follow_redirects=True)

    assert shown.status_code == 200
    assert b"Sign in with your Authentik login" in shown.data


def test_the_invitation_list_shows_information_only(admin_client, jf_server):
    _invite(jf_server, info_only="true", unlimited="true")
    page = admin_client.post("/invite/table").data
    assert b'data-invite-status="info_only"' in page


def test_an_info_only_invite_does_not_need_attention(app, jf_server):
    """It is never used up, so "ends soon and unused" says nothing."""
    from app.services import needs_you

    invite = _invite(jf_server, info_only="true")
    plain = _invite(jf_server)
    now = datetime.now(UTC).replace(tzinfo=None)
    invite.expires = plain.expires = now + timedelta(hours=1)
    db.session.commit()

    ending, _expired = needs_you._unused_invites(now)

    assert plain in ending
    assert invite not in ending
