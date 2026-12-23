"""One Authentik login per person, whatever the order of the invites.

A member who got an Authentik login from one invite (for example for
Audiobookshelf) keeps it when a later invite adds Jellyfin, and the other way
round. The later invite page asks for no password, and the new accounts take
the login's username.
"""

from __future__ import annotations

import re

import pytest
from werkzeug.datastructures import MultiDict

import tests.test_authentik_audiobookshelf as abs_tests
import tests.test_authentik_integration as ak
from app.extensions import db
from app.models import DEFAULT_JELLYFIN_LDAP_PROVIDER, Invitation, MediaServer, User
from app.services.authentik.logins import LoginFinder, signup_plan
from app.services.invites import create_invite
from app.services.media.service import disable_user

# Fixtures shared with the other Authentik tests
ak_config = ak.ak_config
authentik = ak.authentik
jellyfin = ak.jellyfin
jf_server = ak.jf_server
plex_server = ak.plex_server
abs_server = abs_tests.abs_server

PASSWORD = ak.PASSWORD
_invite = ak._invite
_plex_member = ak._plex_member
_sign_up = ak._sign_up


def _sign_up_with_login(client, code, **extra):
    """POST the invite page that shows no email or password fields."""
    return client.post(
        "/invitation/process", data={"code": code, "username": "x", **extra}
    )


def _account(server_type: str, username: str) -> User:
    return (
        User.query.join(MediaServer)
        .filter(MediaServer.server_type == server_type, User.username == username)
        .one()
    )


def _abs_first(client, abs_server, plex_server, plex_name="zoe", abs_name=None):
    """A Plex member signs up for Audiobookshelf first."""
    member = _plex_member(plex_server, plex_name, email="zoe@example.com")
    if abs_name is None:  # the invite is tied to the Plex member
        invite = _invite(
            abs_server, create_authentik_user="true", link_user_id=str(member.id)
        )
        page = client.get(f"/j/{invite.code}").data
        assert b"readonly" not in page  # no login yet: they choose a name
        assert b'name="password"' in page  # and a password
        abs_name = plex_name
    else:  # an invite with a free username
        invite = _invite(abs_server, create_authentik_user="true")
    response = _sign_up(client, invite.code, abs_name, email="zoe@example.com")
    assert response.status_code == 302
    return member


# ─── ABS first, then Jellyfin ───────────────────────────────────────────────


def test_abs_first_then_jellyfin_shares_one_login(
    client, ak_config, authentik, jellyfin, jf_server, abs_server, plex_server
):
    member = _abs_first(client, abs_server, plex_server)
    pk = authentik.user_named("zoe")["pk"]

    invite = _invite(
        jf_server, create_authentik_user="true", link_user_id=str(member.id)
    )
    page = client.get(f"/j/{invite.code}").data
    assert b"You already have a login with this username" in page
    assert b'name="password"' not in page and b'name="email"' not in page

    assert _sign_up_with_login(client, invite.code).status_code == 302

    assert len(authentik.users) == 1
    assert authentik.passwords[pk] == PASSWORD  # unchanged
    jf_user = _account("jellyfin", "zoe")
    assert jf_user.authentik_user_pk == pk
    assert jf_user.email == "zoe@example.com"
    assert jellyfin.provider(jf_user.token) == DEFAULT_JELLYFIN_LDAP_PROVIDER
    # Plex, Audiobookshelf and Jellyfin show as one person
    db.session.refresh(member)
    abs_user = _account("audiobookshelf", "zoe")
    assert member.identity_id is not None
    assert abs_user.identity_id == jf_user.identity_id == member.identity_id


def test_an_abs_login_with_another_name_keeps_its_name(
    admin_client,
    client,
    ak_config,
    authentik,
    jellyfin,
    jf_server,
    abs_server,
    plex_server,
):
    member = _abs_first(
        client, abs_server, plex_server, plex_name="zoe_plex", abs_name="zoe"
    )

    page = admin_client.get("/settings/migration").data
    assert b"Keeps their Authentik login zoe" in page
    assert b"JellyPlex-Watched user mapping" in page

    invite = _invite(
        jf_server, create_authentik_user="true", link_user_id=str(member.id)
    )
    assert b'value="zoe"' in client.get(f"/j/{invite.code}").data
    assert _sign_up_with_login(client, invite.code).status_code == 302

    assert sorted(u["username"] for u in authentik.users.values()) == ["zoe"]
    assert [u["Name"] for u in jellyfin.users.values()] == ["zoe"]
    assert (
        _account("jellyfin", "zoe").authentik_user_pk
        == authentik.user_named("zoe")["pk"]
    )


def test_bulk_plex_member_invites_reuse_logins(
    admin_client,
    client,
    ak_config,
    authentik,
    jellyfin,
    jf_server,
    abs_server,
    plex_server,
):
    member = _abs_first(client, abs_server, plex_server)

    response = admin_client.post(
        "/settings/migration/plex-member-invites",
        data={"jellyfin_server_id": str(jf_server.id), "member_ids": [str(member.id)]},
    )
    assert b"1 invite created" in response.data
    invite = Invitation.query.filter_by(link_user_id=member.id, used=False).one()

    assert _sign_up_with_login(client, invite.code).status_code == 302
    assert len(authentik.users) == 1


def test_a_reuse_invite_cannot_change_the_password(
    client, ak_config, authentik, jellyfin, jf_server, abs_server, plex_server
):
    member = _abs_first(client, abs_server, plex_server)
    pk = authentik.user_named("zoe")["pk"]
    invite = _invite(jf_server, link_user_id=str(member.id))

    response = _sign_up_with_login(
        client,
        invite.code,
        email="someone@else.example",
        password="Taken-Over1",
        confirm_password="Taken-Over1",
    )

    assert response.status_code == 302
    assert authentik.passwords[pk] == PASSWORD
    jf_user = _account("jellyfin", "zoe")
    assert jellyfin.passwords[jf_user.token] != "Taken-Over1"
    assert jf_user.email == "zoe@example.com"


# ─── Jellyfin first, then ABS ───────────────────────────────────────────────


def test_jellyfin_first_then_abs_shares_one_login(
    client, ak_config, authentik, jellyfin, jf_server, abs_server, plex_server
):
    from app.services.authentik.linking import (
        plex_members_for_invites,
        plex_members_to_invite,
    )

    member = _plex_member(plex_server, "zoe", email="zoe@example.com")
    first = _invite(
        jf_server, create_authentik_user="true", link_user_id=str(member.id)
    )
    assert (
        _sign_up(client, first.code, "zoe", email="zoe@example.com").status_code == 302
    )
    pk = authentik.user_named("zoe")["pk"]

    # The Jellyfin list leaves them out; the invite dialog still offers them
    assert member not in plex_members_to_invite()
    assert member in plex_members_for_invites()

    second = _invite(
        abs_server, create_authentik_user="true", link_user_id=str(member.id)
    )
    assert _sign_up_with_login(client, second.code).status_code == 302

    assert len(authentik.users) == 1
    abs_user = _account("audiobookshelf", "zoe")
    assert abs_user.authentik_user_pk == pk
    assert abs_server.fake.named("zoe")["email"] == "zoe@example.com"


def test_someone_with_a_login_gets_another_server(
    client, ak_config, authentik, jellyfin, jf_server, abs_server
):
    first = _invite(jf_server, create_authentik_user="true")
    assert (
        _sign_up(client, first.code, "kim", email="kim@example.com").status_code == 302
    )
    kim = _account("jellyfin", "kim")

    # The invite cannot hand over Kim's own Jellyfin account again
    with pytest.raises(ValueError, match="kim already has an account on Jellyfin"):
        create_invite(
            MultiDict(
                [
                    ("server_ids", str(jf_server.id)),
                    ("server_ids", str(abs_server.id)),
                    ("link_user_id", str(kim.id)),
                ]
            )
        )

    invite = _invite(abs_server, link_user_id=str(kim.id))
    assert _sign_up_with_login(client, invite.code).status_code == 302

    assert len(authentik.users) == 1
    assert _account("audiobookshelf", "kim").authentik_user_pk == kim.authentik_user_pk


def test_the_invite_dialog_offers_people_with_a_login(
    admin_client,
    client,
    ak_config,
    authentik,
    jellyfin,
    jf_server,
    abs_server,
    plex_server,
):
    _abs_first(client, abs_server, plex_server, plex_name="zoe_plex", abs_name="zoe")

    page = admin_client.get(
        f"/invite?server_id={jf_server.id}", headers={"HX-Request": "true"}
    ).data

    assert b"Has an Authentik login: adds these servers to it" in page
    assert b"zoe (Audiobookshelf)" in page
    assert "zoe_plex (Plex) → login zoe".encode() in page


# ─── Edge cases ─────────────────────────────────────────────────────────────


def test_reuse_turns_a_turned_off_login_back_on(
    client, ak_config, authentik, jellyfin, jf_server, abs_server, plex_server
):
    from unittest.mock import patch

    from app.services.media.audiobookshelf import AudiobookshelfClient

    member = _abs_first(client, abs_server, plex_server)
    pk = authentik.user_named("zoe")["pk"]
    with patch.object(AudiobookshelfClient, "disable_user", return_value=True):
        assert disable_user(_account("audiobookshelf", "zoe").id)
    assert authentik.users[pk]["is_active"] is False

    invite = _invite(jf_server, link_user_id=str(member.id))
    assert _sign_up_with_login(client, invite.code).status_code == 302

    assert authentik.users[pk]["is_active"] is True


def test_a_login_deleted_in_authentik_gets_replaced(
    client, ak_config, authentik, jellyfin, jf_server, abs_server, plex_server
):
    member = _abs_first(client, abs_server, plex_server)
    old_pk = authentik.user_named("zoe")["pk"]
    del authentik.users[old_pk]  # an admin deleted it in Authentik
    invite = _invite(
        jf_server, create_authentik_user="true", link_user_id=str(member.id)
    )

    # The page had no password fields; now the invitee must choose one
    retry = _sign_up_with_login(client, invite.code)
    assert retry.status_code == 200
    assert b'name="password"' in retry.data
    assert _account("audiobookshelf", "zoe").authentik_user_pk is None

    assert (
        _sign_up(client, invite.code, "zoe", email="zoe@example.com").status_code == 302
    )
    new = authentik.user_named("zoe")
    assert new["pk"] != old_pk
    assert _account("jellyfin", "zoe").authentik_user_pk == new["pk"]


def test_reuse_needs_the_jellyfin_ldap_plugin(
    client, ak_config, authentik, jellyfin, jf_server, abs_server, plex_server
):
    member = _abs_first(client, abs_server, plex_server)
    jellyfin.providers = [ak.FakeJellyfin.DEFAULT_PROVIDER]
    invite = _invite(jf_server, link_user_id=str(member.id))

    response = _sign_up_with_login(client, invite.code)

    assert response.status_code == 200
    assert b"Your account could not be created" in response.data
    assert jellyfin.users == {}


def test_with_the_ldap_switch_off_the_page_asks_for_a_jellyfin_password(
    client, ak_config, authentik, jellyfin, jf_server, abs_server, plex_server
):
    member = _abs_first(client, abs_server, plex_server)
    pk = authentik.user_named("zoe")["pk"]
    ak_config.jellyfin_ldap_login = False
    db.session.commit()
    invite = _invite(jf_server, link_user_id=str(member.id))

    page = client.get(f"/j/{invite.code}").data
    assert b"Choose a password for your new account" in page
    assert b'name="password"' in page

    assert (
        _sign_up(client, invite.code, "x", email="zoe@example.com").status_code == 302
    )
    assert len(authentik.users) == 1
    assert authentik.passwords[pk] == PASSWORD
    jf_user = _account("jellyfin", "zoe")
    assert jf_user.authentik_user_pk == pk
    assert jellyfin.passwords[jf_user.token] == PASSWORD


def test_two_matching_logins_are_not_guessed(ak_config, abs_server, plex_server):
    # Two people with logins share one email address
    for pk, name in ((10, "ann"), (11, "bea")):
        db.session.add(
            User(
                token=f"abs-{name}",
                username=name,
                email="family@example.com",
                code="x",
                server_id=abs_server.id,
                authentik_user_pk=pk,
            )
        )
    db.session.commit()
    member = _plex_member(plex_server, "cat", email="family@example.com")

    match = LoginFinder().find(member)

    assert match.login is None and match.ambiguous
    invite = _invite(abs_server, link_user_id=str(member.id))
    assert signup_plan(invite).login is None
    assert signup_plan(invite).username is None  # they choose their name


# ─── Bulk Plex member invites with Audiobookshelf ───────────────────────────


def _bulk(admin_client, jf_server, members, abs_value=""):
    return admin_client.post(
        "/settings/migration/plex-member-invites",
        data={
            "jellyfin_server_id": str(jf_server.id),
            "audiobookshelf_server_id": abs_value,
            "member_ids": [str(m.id) for m in members],
        },
    )


def test_bulk_plex_member_invites_can_add_audiobookshelf(
    admin_client,
    client,
    ak_config,
    authentik,
    jellyfin,
    jf_server,
    abs_server,
    plex_server,
):
    pat = _plex_member(plex_server, "pat", email="pat@example.com")
    _plex_member(plex_server, "sam", email="sam@example.com")  # left unselected

    page = admin_client.get("/settings/migration").data
    assert b'name="audiobookshelf_server_id"' in page
    assert b"No, Jellyfin only" in page

    response = _bulk(admin_client, jf_server, [pat], str(abs_server.id))

    assert b"1 invite created" in response.data
    invite = Invitation.query.filter_by(link_user_id=pat.id).one()
    assert sorted(s.server_type for s in invite.servers) == [
        "audiobookshelf",
        "jellyfin",
    ]
    assert b"Audiobookshelf, Jellyfin" in response.data  # open-invites table
    # The form keeps the choice
    assert re.search(
        rf'<option value="{abs_server.id}"\s+selected'.encode(), response.data
    )

    # One signup makes both accounts with one login, under the chosen name
    assert (
        _sign_up(client, invite.code, "patty", email="pat@example.com").status_code
        == 302
    )
    pk = authentik.user_named("patty")["pk"]
    assert len(authentik.users) == 1
    assert _account("jellyfin", "patty").authentik_user_pk == pk
    assert _account("audiobookshelf", "patty").authentik_user_pk == pk


def test_members_already_on_audiobookshelf_get_jellyfin_only(
    admin_client,
    client,
    ak_config,
    authentik,
    jellyfin,
    jf_server,
    abs_server,
    plex_server,
):
    zoe = _abs_first(client, abs_server, plex_server)  # has ABS and a login
    pat = _plex_member(plex_server, "pat", email="pat@example.com")

    response = _bulk(admin_client, jf_server, [zoe, pat], str(abs_server.id))

    assert b"2 invites created" in response.data
    assert b"Jellyfin only, because they are on Audiobookshelf already: zoe" in (
        response.data
    )
    zoe_invite = Invitation.query.filter_by(link_user_id=zoe.id, used=False).one()
    pat_invite = Invitation.query.filter_by(link_user_id=pat.id).one()
    assert [s.server_type for s in zoe_invite.servers] == ["jellyfin"]
    assert len(pat_invite.servers) == 2

    # Zoe's invite reuses her login
    assert _sign_up_with_login(client, zoe_invite.code).status_code == 302
    assert len(authentik.users) == 1
    assert (
        _account("jellyfin", "zoe").authentik_user_pk
        == (authentik.user_named("zoe")["pk"])
    )


def test_bulk_plex_member_invites_default_to_jellyfin_only(
    admin_client, ak_config, jellyfin, jf_server, abs_server, plex_server
):
    pat = _plex_member(plex_server, "pat")
    _bulk(admin_client, jf_server, [pat])
    invite = Invitation.query.filter_by(link_user_id=pat.id).one()
    assert [s.server_type for s in invite.servers] == ["jellyfin"]


def test_bulk_plex_member_invites_refuse_a_wrong_audiobookshelf_server(
    admin_client, ak_config, jellyfin, jf_server, abs_server, plex_server
):
    pat = _plex_member(plex_server, "pat")
    response = _bulk(admin_client, jf_server, [pat], str(jf_server.id))
    assert b"That Audiobookshelf server no longer exists." in response.data
    assert Invitation.query.count() == 0


def test_no_audiobookshelf_choice_without_an_audiobookshelf_server(
    admin_client, ak_config, jellyfin, jf_server, plex_server
):
    _plex_member(plex_server, "pat")
    page = admin_client.get("/settings/migration").data
    assert b'name="member_ids"' in page
    assert b'name="audiobookshelf_server_id"' not in page
