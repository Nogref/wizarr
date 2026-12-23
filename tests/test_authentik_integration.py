"""Authentik integration: invitees get an Authentik login.

FakeAuthentik answers the Authentik API (v3) in memory, and FakeJellyfin the
Jellyfin REST calls that the real JellyfinClient makes. The signups go
through the real invite routes and workflows.
"""

from __future__ import annotations

import re
from typing import Any
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest
from flask_migrate import downgrade, upgrade
from sqlalchemy import create_engine, text
from werkzeug.datastructures import MultiDict

from app import create_app
from app.config import BaseConfig
from app.extensions import db
from app.models import (
    DEFAULT_JELLYFIN_LDAP_PROVIDER,
    AuthentikConfiguration,
    Invitation,
    MediaServer,
    User,
)
from app.services.authentik.client import AuthentikClient, AuthentikError
from app.services.authentik.linking import (
    create_linked_invites,
    linkable_jellyfin_accounts,
)
from app.services.invites import create_invite
from app.services.ldap.encryption import decrypt_credential, encrypt_credential
from app.services.media.jellyfin import JellyfinClient
from app.services.media.service import delete_user, disable_user, enable_user

PASSWORD = "Invitee-Pass1"
AK_URL = "https://auth.example.com"
GROUP_JELLYFIN = "11111111-aaaa-bbbb-cccc-000000000001"
GROUP_FRIENDS = "11111111-aaaa-bbbb-cccc-000000000002"


# ─── Fakes ──────────────────────────────────────────────────────────────────


class FakeResponse:
    def __init__(self, status: int, body: Any = None):
        self.status_code = status
        self._body = body
        self.reason = "OK" if status < 400 else "Error"

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


class FakeAuthentik:
    """The parts of the Authentik API that Wizarr uses."""

    def __init__(self):
        self.users: dict[int, dict] = {}
        self.passwords: dict[int, str] = {}
        self.groups = {
            GROUP_JELLYFIN: {"pk": GROUP_JELLYFIN, "name": "jellyfin", "users": []},
            GROUP_FRIENDS: {"pk": GROUP_FRIENDS, "name": "Friends", "users": []},
        }
        self.next_pk = 10
        self.token = "ak-token"
        self.fail_set_password = False
        self.calls: list[tuple[str, str]] = []

    # requests.Session interface
    def request(self, method, url, headers=None, json=None, params=None, **_kw):
        path = urlsplit(url).path
        self.calls.append((method, path))
        if headers.get("Authorization") != f"Bearer {self.token}":
            return FakeResponse(403, {"detail": "Token invalid/expired"})
        assert path.startswith("/api/v3/")
        return self._route(method, path[len("/api/v3") :], json or {}, params or {})

    def close(self):
        pass

    def add_user(self, username: str) -> int:
        pk = self.next_pk
        self.next_pk += 1
        self.users[pk] = {"pk": pk, "username": username, "is_active": True}
        return pk

    def _route(self, method, path, body, params):
        if method == "GET" and path == "/core/users/me/":
            return FakeResponse(200, {"user": {"username": "wizarr-service"}})
        if method == "GET" and path == "/core/groups/":
            return FakeResponse(
                200,
                {
                    "pagination": {"next": 0},
                    "results": [
                        {"pk": g["pk"], "name": g["name"]} for g in self.groups.values()
                    ],
                },
            )
        if method == "GET" and path == "/core/users/":
            wanted = params.get("username") or params.get("search", "")
            exact = "username" in params
            results = [
                u
                for u in self.users.values()
                if (
                    u["username"] == wanted
                    if exact
                    else wanted.lower() in u["username"].lower()
                )
            ]
            return FakeResponse(200, {"pagination": {"next": 0}, "results": results})
        if method == "POST" and path == "/core/users/":
            if any(u["username"] == body["username"] for u in self.users.values()):
                return FakeResponse(400, {"username": ["This field must be unique."]})
            pk = self.add_user(body["username"])
            self.users[pk].update(body)
            return FakeResponse(201, self.users[pk])
        match = re.fullmatch(r"/core/users/(\d+)/(set_password/)?", path)
        if match:
            pk = int(match.group(1))
            if pk not in self.users:
                return FakeResponse(404, {"detail": "Not found."})
            if method == "GET" and not match.group(2):
                return FakeResponse(200, self.users[pk])
            if match.group(2):
                if self.fail_set_password:
                    return FakeResponse(400, {"password": ["Password is too common."]})
                self.passwords[pk] = body["password"]
                return FakeResponse(204)
            if method == "PATCH":
                self.users[pk].update(body)
                return FakeResponse(200, self.users[pk])
            if method == "DELETE":
                del self.users[pk]
                for group in self.groups.values():
                    if pk in group["users"]:
                        group["users"].remove(pk)
                return FakeResponse(204)
        match = re.fullmatch(r"/core/groups/([\w-]+)/add_user/", path)
        if match and method == "POST":
            self.groups[match.group(1)]["users"].append(body["pk"])
            return FakeResponse(204)
        raise AssertionError(f"unexpected Authentik call {method} {path}")

    def user_named(self, username: str) -> dict | None:
        return next((u for u in self.users.values() if u["username"] == username), None)


class FakeJellyfin:
    """In-memory Jellyfin users, served to the real JellyfinClient."""

    DEFAULT_PROVIDER = (
        "Jellyfin.Server.Implementations.Users.DefaultAuthenticationProvider"
    )

    def __init__(self):
        self.users: dict[str, dict] = {}
        self.passwords: dict[str, str] = {}
        self.fail_create = False
        self._next = 1
        # The auth providers that GET /Auth/Providers lists
        self.providers = [self.DEFAULT_PROVIDER, DEFAULT_JELLYFIN_LDAP_PROVIDER]

    def add(self, name: str, *, admin: bool = False) -> str:
        uid = f"jf{self._next:03d}"
        self._next += 1
        self.users[uid] = {
            "Id": uid,
            "Name": name,
            "Policy": {
                "IsAdministrator": admin,
                "AuthenticationProviderId": self.DEFAULT_PROVIDER,
                "EnableAllFolders": True,
                "EnabledFolders": [],
            },
        }
        return uid

    def get(self, _client, path, **_kw):
        if path == "/Auth/Providers":
            return FakeResponse(
                200, [{"Name": p.rsplit(".", 1)[-1], "Id": p} for p in self.providers]
            )
        if path == "/Library/MediaFolders":
            return FakeResponse(200, {"Items": [{"Id": "lib1", "Name": "Movies"}]})
        match = re.fullmatch(r"/Users/(\w+)", path)
        if match:
            user = self.users.get(match.group(1))
            if user is None:
                exc = RuntimeError("404")
                exc.response = FakeResponse(404)  # type: ignore[attr-defined]
                raise exc
            return FakeResponse(200, user)
        if path == "/Users":
            return FakeResponse(200, list(self.users.values()))
        raise AssertionError(f"unexpected Jellyfin GET {path}")

    def post(self, _client, path, json=None, **_kw):
        if path == "/Users/New":
            if self.fail_create:
                raise RuntimeError("Jellyfin is down")
            uid = self.add(json["Name"])
            self.passwords[uid] = json["Password"]
            return FakeResponse(200, self.users[uid])
        match = re.fullmatch(r"/Users/(\w+)(/Policy|/Password)?", path)
        assert match, path
        uid, suffix = match.group(1), match.group(2)
        if suffix == "/Policy":
            self.users[uid]["Policy"] = dict(json)
        elif suffix == "/Password":
            self.passwords[uid] = json["NewPw"]
        else:
            if any(
                u["Name"].lower() == json["Name"].lower() and i != uid
                for i, u in self.users.items()
            ):
                raise RuntimeError("name taken")
            self.users[uid]["Name"] = json["Name"]
        return FakeResponse(204)

    def delete(self, _client, path, **_kw):
        self.users.pop(path.rsplit("/", 1)[1], None)
        return FakeResponse(204)

    def provider(self, uid: str) -> str:
        return self.users[uid]["Policy"]["AuthenticationProviderId"]


# ─── Fixtures ───────────────────────────────────────────────────────────────


@pytest.fixture
def authentik():
    fake = FakeAuthentik()
    with patch(
        "app.services.authentik.client.outbound.guarded_session", return_value=fake
    ):
        yield fake


@pytest.fixture
def jellyfin():
    fake = FakeJellyfin()

    def bind(name):
        method = getattr(fake, name)
        return lambda self, *a, **kw: method(self, *a, **kw)

    with (
        patch.object(JellyfinClient, "get", bind("get")),
        patch.object(JellyfinClient, "post", bind("post")),
        patch.object(JellyfinClient, "delete", bind("delete")),
    ):
        yield fake


@pytest.fixture
def ak_config(session, authentik):
    config = AuthentikConfiguration(
        enabled=True,
        url=AK_URL,
        api_token_encrypted=encrypt_credential(authentik.token),
        group_pks=[GROUP_JELLYFIN],
        user_type="external",
        user_path="users/wizarr",
    )
    session.add(config)
    session.commit()
    yield config
    db.session.rollback()
    AuthentikConfiguration.query.delete()
    db.session.commit()


@pytest.fixture
def jf_server(session):
    server = MediaServer(
        name="Jellyfin",
        server_type="jellyfin",
        url="http://jellyfin.local",
        api_key="jf-key",
        verified=True,
    )
    session.add(server)
    session.commit()
    return server


def _existing_member(jellyfin, server, name="PlexAlice", *, admin=False) -> User:
    """A Jellyfin account that Plex2Jellyfin made and Wizarr synced."""
    uid = jellyfin.add(name, admin=admin)
    user = User(
        token=uid,
        username=name,
        email="empty",
        code="empty",
        server_id=server.id,
        is_admin=admin,
    )
    db.session.add(user)
    db.session.commit()
    return user


def _invite(server, **form) -> Invitation:
    data = {"server_ids": str(server.id), "expires": "month"}
    data.update(form)
    return create_invite(MultiDict(data))


def _sign_up(client, code, username, email="alice@example.com"):
    return client.post(
        "/invitation/process",
        data={
            "code": code,
            "username": username,
            "email": email,
            "password": PASSWORD,
            "confirm_password": PASSWORD,
        },
    )


# ─── Client ─────────────────────────────────────────────────────────────────


def test_client_reports_field_errors(authentik):
    authentik.add_user("taken")
    client = AuthentikClient(AK_URL, authentik.token)
    with pytest.raises(AuthentikError) as info:
        client.create_user(username="taken", email="a@b.c")
    assert info.value.status == 400
    assert "must be unique" in str(info.value)
    assert info.value.field_errors == {"username": ["This field must be unique."]}


def test_client_accepts_a_url_with_the_api_path(authentik):
    client = AuthentikClient(f"{AK_URL}/api/v3/", authentik.token)
    assert client.check_connection() == (
        True,
        "Connected to Authentik as wizarr-service.",
    )
    assert authentik.calls[-1] == ("GET", "/api/v3/core/users/me/")


def test_client_check_connection_with_a_bad_token(authentik):
    ok, message = AuthentikClient(AK_URL, "wrong").check_connection()
    assert not ok
    assert "rejected the API token" in message


def test_client_finds_users_without_letter_case(authentik):
    authentik.add_user("Alice")
    client = AuthentikClient(AK_URL, authentik.token)
    assert client.find_user("alice")["username"] == "Alice"
    assert client.find_user("bob") is None


def test_client_lists_groups_sorted(authentik):
    groups = AuthentikClient(AK_URL, authentik.token).list_groups()
    assert [g["name"] for g in groups] == ["Friends", "jellyfin"]


# ─── Signup: new person ─────────────────────────────────────────────────────


def test_signup_creates_authentik_user_and_ldap_jellyfin_account(
    client, ak_config, authentik, jellyfin, jf_server
):
    invite = _invite(jf_server, create_authentik_user="true")

    response = _sign_up(client, invite.code, "alice")

    assert response.status_code == 302
    ak_user = authentik.user_named("alice")
    assert ak_user is not None
    assert ak_user["email"] == "alice@example.com"
    assert ak_user["type"] == "external"
    assert ak_user["path"] == "users/wizarr"
    assert ak_user["attributes"] == {"wizarr_invite": invite.code}
    assert authentik.passwords[ak_user["pk"]] == PASSWORD
    assert authentik.groups[GROUP_JELLYFIN]["users"] == [ak_user["pk"]]
    assert authentik.groups[GROUP_FRIENDS]["users"] == []

    user = User.query.filter_by(username="alice").one()
    assert user.authentik_user_pk == ak_user["pk"]
    assert jellyfin.provider(user.token) == DEFAULT_JELLYFIN_LDAP_PROVIDER


def test_signup_without_the_option_makes_no_authentik_user(
    client, ak_config, authentik, jellyfin, jf_server
):
    invite = _invite(jf_server)

    assert _sign_up(client, invite.code, "alice").status_code == 302

    assert authentik.users == {}
    user = User.query.filter_by(username="alice").one()
    assert user.authentik_user_pk is None
    assert "LDAP" not in jellyfin.provider(user.token)


def test_ldap_switch_can_be_turned_off(
    client, ak_config, authentik, jellyfin, jf_server
):
    ak_config.jellyfin_ldap_login = False
    db.session.commit()
    invite = _invite(jf_server, create_authentik_user="true")

    assert _sign_up(client, invite.code, "alice").status_code == 302

    user = User.query.filter_by(username="alice").one()
    assert user.authentik_user_pk is not None
    assert "LDAP" not in jellyfin.provider(user.token)


def test_signup_refuses_a_username_authentik_has(
    client, ak_config, authentik, jellyfin, jf_server
):
    authentik.add_user("Alice")
    invite = _invite(jf_server, create_authentik_user="true")

    response = _sign_up(client, invite.code, "alice")

    assert response.status_code == 200
    assert b"already taken" in response.data
    assert len(authentik.users) == 1
    assert jellyfin.users == {}
    assert User.query.count() == 0


def test_failed_password_removes_the_authentik_user(
    client, ak_config, authentik, jellyfin, jf_server
):
    authentik.fail_set_password = True
    invite = _invite(jf_server, create_authentik_user="true")

    response = _sign_up(client, invite.code, "alice")

    assert b"could not be created" in response.data
    assert authentik.users == {}
    assert jellyfin.users == {}


def test_failed_jellyfin_account_removes_the_authentik_user(
    client, ak_config, authentik, jellyfin, jf_server
):
    jellyfin.fail_create = True
    invite = _invite(jf_server, create_authentik_user="true")

    _sign_up(client, invite.code, "alice")
    assert authentik.users == {}

    # The invitee can try again with the same username.
    jellyfin.fail_create = False
    assert _sign_up(client, invite.code, "alice").status_code == 302
    assert authentik.user_named("alice") is not None


def test_turned_off_integration_ignores_the_invite_option(
    client, ak_config, authentik, jellyfin, jf_server
):
    invite = _invite(jf_server, create_authentik_user="true")
    ak_config.enabled = False
    db.session.commit()

    assert _sign_up(client, invite.code, "alice").status_code == 302
    assert authentik.users == {}


# ─── Signup: existing member ────────────────────────────────────────────────


def test_linked_signup_renames_the_existing_account(
    client, ak_config, authentik, jellyfin, jf_server
):
    member = _existing_member(jellyfin, jf_server, "PlexAlice")
    token = member.token
    invite = _invite(
        jf_server, create_authentik_user="true", link_user_id=str(member.id)
    )

    response = _sign_up(client, invite.code, "alice")

    assert response.status_code == 302
    # No new Jellyfin account: the old one has the new name and password.
    assert list(jellyfin.users) == [token]
    assert jellyfin.users[token]["Name"] == "alice"
    assert jellyfin.passwords[token] == PASSWORD
    assert jellyfin.provider(token) == DEFAULT_JELLYFIN_LDAP_PROVIDER
    # The same Wizarr row, now owned by the invite.
    assert User.query.count() == 1
    user = db.session.get(User, member.id)
    assert (user.username, user.email, user.code) == (
        "alice",
        "alice@example.com",
        invite.code,
    )
    assert user.authentik_user_pk == authentik.user_named("alice")["pk"]
    db.session.refresh(invite)
    assert invite.used is True


def test_linked_signup_can_keep_the_old_name(
    client, ak_config, authentik, jellyfin, jf_server
):
    member = _existing_member(jellyfin, jf_server, "alice")
    invite = _invite(
        jf_server, create_authentik_user="true", link_user_id=str(member.id)
    )

    assert _sign_up(client, invite.code, "alice").status_code == 302
    assert jellyfin.users[member.token]["Name"] == "alice"
    assert authentik.user_named("alice") is not None


def test_linked_signup_keeps_library_access_unless_the_invite_names_libraries(
    client, ak_config, authentik, jellyfin, jf_server
):
    member = _existing_member(jellyfin, jf_server)
    jellyfin.users[member.token]["Policy"]["EnabledFolders"] = ["kids"]
    jellyfin.users[member.token]["Policy"]["EnableAllFolders"] = False
    invite = _invite(
        jf_server, create_authentik_user="true", link_user_id=str(member.id)
    )

    _sign_up(client, invite.code, "alice")

    policy = jellyfin.users[member.token]["Policy"]
    assert policy["EnabledFolders"] == ["kids"]
    assert policy["EnableAllFolders"] is False


def test_linked_signup_when_the_account_was_deleted_in_jellyfin(
    client, ak_config, authentik, jellyfin, jf_server
):
    member = _existing_member(jellyfin, jf_server)
    invite = _invite(
        jf_server, create_authentik_user="true", link_user_id=str(member.id)
    )
    jellyfin.users.clear()

    response = _sign_up(client, invite.code, "alice")

    assert response.status_code == 200
    assert b"no longer exists" in response.data
    assert authentik.users == {}


# ─── Invite creation ────────────────────────────────────────────────────────


def test_linked_invite_is_single_use(ak_config, jellyfin, jf_server):
    member = _existing_member(jellyfin, jf_server)
    invite = _invite(
        jf_server,
        create_authentik_user="true",
        link_user_id=str(member.id),
        unlimited="true",
    )
    assert invite.unlimited is False
    assert invite.link_user_id == member.id


def test_linked_invite_cannot_include_plex(ak_config, jellyfin, jf_server):
    member = _existing_member(jellyfin, jf_server)
    plex = MediaServer(name="Plex", server_type="plex", url="http://plex", api_key="k")
    db.session.add(plex)
    db.session.commit()
    with pytest.raises(ValueError, match="cannot include Plex"):
        create_invite(
            MultiDict(
                [
                    ("server_ids", str(jf_server.id)),
                    ("server_ids", str(plex.id)),
                    ("link_user_id", str(member.id)),
                ]
            )
        )


def test_linked_invite_needs_the_accounts_server(ak_config, jellyfin, jf_server):
    member = _existing_member(jellyfin, jf_server)
    other = MediaServer(
        name="Jellyfin 2", server_type="jellyfin", url="http://jf2", api_key="k"
    )
    db.session.add(other)
    db.session.commit()
    with pytest.raises(ValueError, match="selected for this invite"):
        _invite(other, link_user_id=str(member.id))


def test_one_unused_invite_per_account(ak_config, jellyfin, jf_server):
    member = _existing_member(jellyfin, jf_server)
    _invite(jf_server, link_user_id=str(member.id))
    with pytest.raises(ValueError, match="exists already"):
        _invite(jf_server, link_user_id=str(member.id))


def test_bulk_invites_skip_admins_and_linked_accounts(
    ak_config, authentik, jellyfin, jf_server
):
    alice = _existing_member(jellyfin, jf_server, "alice")
    bob = _existing_member(jellyfin, jf_server, "bob")
    _existing_member(jellyfin, jf_server, "admin", admin=True)
    carol = _existing_member(jellyfin, jf_server, "carol")
    carol.authentik_user_pk = 99
    db.session.commit()
    _invite(jf_server, link_user_id=str(bob.id))

    made = create_linked_invites(jf_server)

    assert [m.username for m in made] == ["alice"]
    invite = Invitation.query.filter_by(code=made[0].code).one()
    assert invite.link_user_id == alice.id
    assert invite.create_authentik_user is True
    assert invite.unlimited is False
    assert linkable_jellyfin_accounts() == []


# ─── Removal and expiry ─────────────────────────────────────────────────────


def _signed_up_user(client, invite_server, authentik, username="alice") -> User:
    invite = _invite(invite_server, create_authentik_user="true")
    assert _sign_up(client, invite.code, username).status_code == 302
    return User.query.filter_by(username=username).one()


def test_delete_deactivates_the_authentik_user(
    client, ak_config, authentik, jellyfin, jf_server
):
    user = _signed_up_user(client, jf_server, authentik)
    pk = user.authentik_user_pk

    delete_user(user.id)

    assert authentik.users[pk]["is_active"] is False


def test_disable_and_enable_follow_to_authentik(
    client, ak_config, authentik, jellyfin, jf_server
):
    user = _signed_up_user(client, jf_server, authentik)
    pk = user.authentik_user_pk
    with (
        patch.object(JellyfinClient, "disable_user", return_value=True),
        patch.object(JellyfinClient, "enable_user", return_value=True),
    ):
        assert disable_user(user.id)
        assert authentik.users[pk]["is_active"] is False
        assert enable_user(user.id)
        assert authentik.users[pk]["is_active"] is True


def test_delete_keeps_login_while_another_account_uses_it(
    client, ak_config, authentik, jellyfin, jf_server
):
    user = _signed_up_user(client, jf_server, authentik)
    pk = user.authentik_user_pk
    second = MediaServer(
        name="Jellyfin 2", server_type="jellyfin", url="http://jf2", api_key="k"
    )
    db.session.add(second)
    db.session.commit()
    db.session.add(
        User(
            token="other",
            username="alice",
            email="alice@example.com",
            code="x",
            server_id=second.id,
            authentik_user_pk=pk,
        )
    )
    db.session.commit()

    delete_user(user.id)

    assert authentik.users[pk]["is_active"] is True


# ─── Settings page ──────────────────────────────────────────────────────────


def test_settings_page_saves_and_lists_groups(admin_client, authentik, session):
    response = admin_client.post(
        "/settings/authentik",
        data={
            "enabled": "y",
            "url": AK_URL + "/",
            "api_token": authentik.token,
            "verify_cert": "y",
            "user_type": "internal",
            "user_path": "users/media",
            "group_pks": [GROUP_FRIENDS],
            "jellyfin_ldap_login": "y",
            "jellyfin_auth_provider": DEFAULT_JELLYFIN_LDAP_PROVIDER,
        },
    )
    try:
        assert response.status_code == 200
        assert b"Authentik settings saved" in response.data
        config = AuthentikConfiguration.query.one()
        assert config.url == AK_URL
        assert decrypt_credential(config.api_token_encrypted) == authentik.token
        assert config.group_pks == [GROUP_FRIENDS]
        assert config.user_type == "internal"

        page = admin_client.get("/settings/authentik").data
        assert b"Friends" in page
        assert re.search(rb'value="%s"\s+checked' % GROUP_FRIENDS.encode(), page)
    finally:
        AuthentikConfiguration.query.delete()
        db.session.commit()


def test_settings_test_endpoint(admin_client, authentik, session):
    ok = admin_client.post(
        "/settings/authentik/test", data={"url": AK_URL, "api_token": authentik.token}
    )
    assert b"Connected to Authentik as wizarr-service" in ok.data
    bad = admin_client.post(
        "/settings/authentik/test", data={"url": AK_URL, "api_token": "nope"}
    )
    assert b"rejected the API token" in bad.data


def test_bulk_invites_from_the_settings_page(
    admin_client, ak_config, authentik, jellyfin, jf_server
):
    _existing_member(jellyfin, jf_server, "alice")
    _existing_member(jellyfin, jf_server, "bob")

    response = admin_client.post(
        "/settings/migration/linked-invites",
        data={"server_id": str(jf_server.id), "expires": "week"},
    )

    assert response.status_code == 200
    assert b"2 invites created" in response.data
    assert re.search(rb"alice,http://localhost/j/\w+", response.data)
    assert Invitation.query.filter(Invitation.link_user_id.isnot(None)).count() == 2


def test_invite_modal_offers_the_existing_accounts(
    admin_client, ak_config, jellyfin, jf_server
):
    _existing_member(jellyfin, jf_server, "PlexAlice")
    page = admin_client.get(
        f"/invite?server_id={jf_server.id}", headers={"HX-Request": "true"}
    ).data
    assert b"Create Authentik login" in page
    assert b"PlexAlice (Jellyfin)" in page


# ─── Migration ──────────────────────────────────────────────────────────────

REVISION = "20261206_authentik"


@pytest.fixture
def engine(tmp_path):
    db_url = f"sqlite:///{tmp_path / 'migration.db'}"

    class Config(BaseConfig):
        TESTING = True
        SQLALCHEMY_DATABASE_URI = db_url

    app = create_app(Config)  # type: ignore[arg-type]
    engine = create_engine(db_url)
    with app.app_context():
        upgrade(revision=f"{REVISION}-1")
        yield engine
    engine.dispose()


def test_migration_adds_and_removes_the_columns(engine):
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO media_server (id, name, server_type, url, verified,"
                " allow_downloads, allow_live_tv, allow_mobile_uploads, created_at)"
                " VALUES (1, 'JF', 'jellyfin', 'http://jf', 1, 0, 0, 0, '2026-01-01')"
            )
        )
        conn.execute(
            text(
                'INSERT INTO "user" (id, token, username, code, server_id)'
                " VALUES (1, 't1', 'alice', 'c1', 1)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO invitation (id, code, used, created, server_id)"
                " VALUES (1, 'INV1', 0, '2026-01-01', 1)"
            )
        )

    upgrade(revision=REVISION)
    with engine.connect() as conn:
        user_cols = {r[1] for r in conn.execute(text('PRAGMA table_info("user")'))}
        inv_cols = {r[1] for r in conn.execute(text("PRAGMA table_info(invitation)"))}
        assert "authentik_user_pk" in user_cols
        assert {"create_authentik_user", "link_user_id"} <= inv_cols
        conn.execute(text("SELECT * FROM authentik_configuration")).all()

    downgrade(revision=f"{REVISION}-1")
    with engine.connect() as conn:
        user_cols = {r[1] for r in conn.execute(text('PRAGMA table_info("user")'))}
        inv_cols = {r[1] for r in conn.execute(text("PRAGMA table_info(invitation)"))}
        assert "authentik_user_pk" not in user_cols
        assert "link_user_id" not in inv_cols
        # The rebuild kept the rows.
        counts = conn.execute(
            text(
                'SELECT (SELECT count(*) FROM "user"), (SELECT count(*) FROM invitation)'
            )
        ).one()
        assert counts == (1, 1)


def test_settings_page_needs_a_token_the_first_time(admin_client, session):
    response = admin_client.post(
        "/settings/authentik",
        data={
            "enabled": "y",
            "url": AK_URL,
            "user_type": "external",
            "user_path": "users/wizarr",
            "jellyfin_auth_provider": DEFAULT_JELLYFIN_LDAP_PROVIDER,
        },
    )
    assert b"Enter the API token." in response.data
    assert AuthentikConfiguration.query.count() == 0


# ─── Plex members moving to Jellyfin ────────────────────────────────────────


@pytest.fixture
def plex_server(session):
    server = MediaServer(
        name="Plex", server_type="plex", url="http://plex.local", api_key="k"
    )
    session.add(server)
    session.commit()
    return server


def _plex_member(server, name, *, admin=False, email="member@plex.tv") -> User:
    user = User(
        token=f"plex-{name}",
        username=name,
        email=email,
        code="empty",
        server_id=server.id,
        is_admin=admin,
    )
    db.session.add(user)
    db.session.commit()
    return user


def test_plex_member_chooses_their_username(
    client, ak_config, authentik, jellyfin, jf_server, plex_server
):
    member = _plex_member(plex_server, "SuperLongPlexName99")
    invite = _invite(
        jf_server, create_authentik_user="true", link_user_id=str(member.id)
    )

    page = client.get(f"/j/{invite.code}")
    assert b'value="SuperLongPlexName99"' not in page.data
    assert b"readonly" not in page.data

    # The invitee picks the name; the accounts are still linked as one person.
    response = _sign_up(client, invite.code, "newname")

    assert response.status_code == 302
    assert [u["Name"] for u in jellyfin.users.values()] == ["newname"]
    ak_user = authentik.user_named("newname")
    assert ak_user is not None
    jf_user = User.query.filter_by(server_id=jf_server.id).one()
    assert jf_user.username == "newname"
    assert jf_user.authentik_user_pk == ak_user["pk"]
    # Wizarr shows the Plex and Jellyfin accounts as one person.
    db.session.refresh(member)
    assert member.identity_id is not None
    assert jf_user.identity_id == member.identity_id


def test_plex_member_name_taken_in_authentik(
    client, ak_config, authentik, jellyfin, jf_server, plex_server
):
    authentik.add_user("bob")
    member = _plex_member(plex_server, "bob")
    invite = _invite(
        jf_server, create_authentik_user="true", link_user_id=str(member.id)
    )

    response = _sign_up(client, invite.code, "bob")

    assert response.status_code == 200
    assert b"This username is already taken" in response.data
    assert jellyfin.users == {}


def test_plex_member_invite_without_authentik(
    client, ak_config, authentik, jellyfin, jf_server, plex_server
):
    member = _plex_member(plex_server, "carol")
    invite = _invite(jf_server, link_user_id=str(member.id))

    assert _sign_up(client, invite.code, "carol2").status_code == 302

    assert [u["Name"] for u in jellyfin.users.values()] == ["carol2"]
    assert authentik.users == {}


def test_plex_member_invite_rules(ak_config, jellyfin, jf_server, plex_server):
    member = _plex_member(plex_server, "dave")
    with pytest.raises(ValueError, match="cannot include Plex"):
        create_invite(
            MultiDict(
                [
                    ("server_ids", str(jf_server.id)),
                    ("server_ids", str(plex_server.id)),
                    ("link_user_id", str(member.id)),
                ]
            )
        )
    _existing_member(jellyfin, jf_server, "Dave")
    with pytest.raises(ValueError, match="already has an account named dave"):
        _invite(jf_server, link_user_id=str(member.id))


def test_plex_members_to_invite(ak_config, jellyfin, jf_server, plex_server):
    from app.services.authentik.linking import plex_members_to_invite

    alice = _plex_member(plex_server, "alice")
    _plex_member(plex_server, "owner", admin=True)
    _plex_member(plex_server, "Bob")
    _existing_member(jellyfin, jf_server, "bob")  # has a Jellyfin account
    carol = _plex_member(plex_server, "carol")
    _invite(jf_server, link_user_id=str(carol.id))  # has an invite

    assert plex_members_to_invite(plex_server.id, jf_server.id) == [alice]


def test_bulk_plex_member_invites_for_the_selected_members(
    admin_client, ak_config, authentik, jellyfin, jf_server, plex_server
):
    alice = _plex_member(plex_server, "alice")
    _plex_member(plex_server, "bob")
    carol = _plex_member(plex_server, "carol")

    page = admin_client.get("/settings/migration").data
    for name in (b"alice", b"bob", b"carol"):
        assert name in page
    assert page.count(b'name="member_ids"') == 3

    response = admin_client.post(
        "/settings/migration/plex-member-invites",
        data={
            "jellyfin_server_id": str(jf_server.id),
            "expires": "month",
            "member_ids": [str(alice.id), str(carol.id)],
        },
    )

    assert b"2 invites created" in response.data
    assert re.search(rb"alice,http://localhost/j/\w+", response.data)
    assert re.search(rb"carol,http://localhost/j/\w+", response.data)
    assert b"bob,http" not in response.data
    invites = Invitation.query.filter(Invitation.link_user_id.isnot(None)).all()
    assert sorted(i.link_user_id for i in invites) == sorted([alice.id, carol.id])
    assert all(i.create_authentik_user and not i.unlimited for i in invites)
    assert all([s.id for s in i.servers] == [jf_server.id] for i in invites)
    # Bob is still offered; the others have invites now.
    page = admin_client.get("/settings/migration").data
    assert page.count(b'name="member_ids"') == 1


def test_bulk_plex_member_invites_need_a_selection(
    admin_client, ak_config, jellyfin, jf_server, plex_server
):
    _plex_member(plex_server, "alice")
    response = admin_client.post(
        "/settings/migration/plex-member-invites",
        data={"jellyfin_server_id": str(jf_server.id), "expires": "month"},
    )
    assert b"Select at least one Plex member." in response.data
    assert Invitation.query.count() == 0


def test_bulk_plex_member_invites_skip_members_who_got_an_account(
    admin_client, ak_config, jellyfin, jf_server, plex_server
):
    alice = _plex_member(plex_server, "alice")
    bob = _plex_member(plex_server, "bob")
    # Bob got a Jellyfin account after the page was loaded.
    _existing_member(jellyfin, jf_server, "Bob")

    response = admin_client.post(
        "/settings/migration/plex-member-invites",
        data={
            "jellyfin_server_id": str(jf_server.id),
            "member_ids": [str(alice.id), str(bob.id)],
        },
    )

    assert b"1 invite created" in response.data
    assert b"No invite for: bob: already has a Jellyfin account" in response.data
    assert [i.link_user_id for i in Invitation.query.all()] == [alice.id]


def test_invite_modal_offers_plex_members(
    admin_client, ak_config, jellyfin, jf_server, plex_server
):
    _plex_member(plex_server, "PlexOnlyPete")
    page = admin_client.get(
        f"/invite?server_id={jf_server.id}", headers={"HX-Request": "true"}
    ).data
    assert b"Plex member: keeps their Plex username" in page
    assert b"PlexOnlyPete (Plex)" in page


# ─── Wizard bundle for Plex member invites ──────────────────────────────────


def _bundle(name: str):
    from app.models import WizardBundle

    bundle = WizardBundle(name=name)
    db.session.add(bundle)
    db.session.commit()
    return bundle


def test_plex_member_invites_use_the_chosen_bundle(
    admin_client, ak_config, jellyfin, jf_server, plex_server
):
    _bundle("Jellyfin basics")
    movers = _bundle("Plex to Jellyfin")
    alice = _plex_member(plex_server, "alice")
    bob = _plex_member(plex_server, "bob")
    _plex_member(plex_server, "carol")  # not chosen, so the form stays

    page = admin_client.get("/settings/migration").data
    assert b'name="wizard_bundle_id"' in page
    assert b"Plex to Jellyfin" in page

    response = admin_client.post(
        "/settings/migration/plex-member-invites",
        data={
            "jellyfin_server_id": str(jf_server.id),
            "expires": "week",
            "wizard_bundle_id": str(movers.id),
            "member_ids": [str(alice.id), str(bob.id)],
        },
    )

    assert b"2 invites created" in response.data
    invites = Invitation.query.filter(Invitation.link_user_id.isnot(None)).all()
    assert [i.wizard_bundle_id for i in invites] == [movers.id, movers.id]
    # The open-invites table names the bundle (2 rows), and the form keeps
    # the choice (1 option).
    assert response.data.count(b"Plex to Jellyfin") == 3
    assert re.search(
        rf'<option value="{movers.id}"\s+selected'.encode(),
        response.data,
    )


def test_plex_member_invites_default_to_the_automatic_wizard(
    admin_client, ak_config, jellyfin, jf_server, plex_server
):
    _bundle("Plex to Jellyfin")
    alice = _plex_member(plex_server, "alice")

    admin_client.post(
        "/settings/migration/plex-member-invites",
        data={
            "jellyfin_server_id": str(jf_server.id),
            "wizard_bundle_id": "",
            "member_ids": [str(alice.id)],
        },
    )

    assert Invitation.query.one().wizard_bundle_id is None


def test_plex_member_invites_refuse_a_missing_bundle(
    admin_client, ak_config, jellyfin, jf_server, plex_server
):
    alice = _plex_member(plex_server, "alice")

    response = admin_client.post(
        "/settings/migration/plex-member-invites",
        data={
            "jellyfin_server_id": str(jf_server.id),
            "wizard_bundle_id": "999",
            "member_ids": [str(alice.id)],
        },
    )

    assert b"That wizard bundle no longer exists." in response.data
    assert Invitation.query.count() == 0


def test_no_bundle_choice_without_bundles(
    admin_client, ak_config, jellyfin, jf_server, plex_server
):
    _plex_member(plex_server, "alice")
    page = admin_client.get("/settings/migration").data
    assert b'name="member_ids"' in page
    assert b'name="wizard_bundle_id"' not in page


# ─── Expired invites ────────────────────────────────────────────────────────


def _expire(invite: Invitation) -> None:
    from datetime import UTC, datetime, timedelta

    invite.expires = datetime.now(UTC) - timedelta(minutes=1)
    db.session.commit()


def test_an_expired_invite_frees_the_plex_member(
    ak_config, jellyfin, jf_server, plex_server
):
    from app.services.authentik.linking import (
        pending_linked_invites,
        plex_members_to_invite,
    )

    member = _plex_member(plex_server, "erin")
    old = _invite(jf_server, link_user_id=str(member.id))
    assert plex_members_to_invite(plex_server.id, jf_server.id) == []

    _expire(old)

    assert plex_members_to_invite(plex_server.id, jf_server.id) == [member]
    assert pending_linked_invites() == []
    new = _invite(jf_server, link_user_id=str(member.id))
    assert pending_linked_invites() == [new]


def test_an_expired_invite_frees_the_jellyfin_account(ak_config, jellyfin, jf_server):
    account = _existing_member(jellyfin, jf_server, "frank")
    old = _invite(jf_server, link_user_id=str(account.id))
    assert linkable_jellyfin_accounts(jf_server.id) == []

    _expire(old)

    assert linkable_jellyfin_accounts(jf_server.id) == [account]
    _invite(jf_server, link_user_id=str(account.id))  # no "exists already"


def test_an_open_invite_still_blocks_a_second_one(ak_config, jellyfin, jf_server):
    account = _existing_member(jellyfin, jf_server, "gail")
    _invite(jf_server, link_user_id=str(account.id))
    with pytest.raises(ValueError, match="unused invite for this member"):
        _invite(jf_server, link_user_id=str(account.id))


# ─── Accounts removed outside delete_user() ─────────────────────────────────


def test_a_sync_that_drops_the_account_turns_the_login_off(
    client, ak_config, authentik, jellyfin, jf_server
):
    user = _signed_up_user(client, jf_server, authentik, "gina")
    pk = user.authentik_user_pk

    # An admin deletes the account in Jellyfin itself; Wizarr's sync runs.
    jellyfin.users.pop(user.token)
    jellyfin.add("someone-else")  # Wizarr prunes only when Jellyfin lists users
    JellyfinClient(media_server=jf_server).list_users()

    assert User.query.filter_by(username="gina").first() is None
    assert authentik.users[pk]["is_active"] is False


def test_a_sync_keeps_the_login_of_a_person_with_another_account(
    client, ak_config, authentik, jellyfin, jf_server
):
    user = _signed_up_user(client, jf_server, authentik, "hal")
    pk = user.authentik_user_pk
    other = MediaServer(
        name="JF2", server_type="jellyfin", url="http://jf2", api_key="k"
    )
    db.session.add(other)
    db.session.commit()
    db.session.add(
        User(
            token="x",
            username="hal",
            email="h@x",
            code="c",
            server_id=other.id,
            authentik_user_pk=pk,
        )
    )
    db.session.commit()

    jellyfin.users.pop(user.token)
    jellyfin.add("someone-else")
    JellyfinClient(media_server=jf_server).list_users()

    assert authentik.users[pk]["is_active"] is True


def test_a_rolled_back_delete_keeps_the_login(
    client, ak_config, authentik, jellyfin, jf_server
):
    user = _signed_up_user(client, jf_server, authentik, "ivy")
    pk = user.authentik_user_pk

    delete_user(user.id, commit=False)
    db.session.rollback()

    assert User.query.filter_by(username="ivy").one()
    assert authentik.users[pk]["is_active"] is True


def test_removing_a_server_account_turns_the_login_off(
    client, ak_config, authentik, jellyfin, jf_server
):
    from app.services.media.service import remove_user_from_server

    user = _signed_up_user(client, jf_server, authentik, "jay")
    pk = user.authentik_user_pk

    assert remove_user_from_server(user.id, jf_server.id)

    assert authentik.users[pk]["is_active"] is False


# ─── Jellyfin LDAP plugin check ─────────────────────────────────────────────


def test_signup_keeps_the_jellyfin_password_without_the_ldap_plugin(
    client, ak_config, authentik, jellyfin, jf_server
):
    jellyfin.providers = [FakeJellyfin.DEFAULT_PROVIDER]  # plugin not installed
    invite = _invite(jf_server, create_authentik_user="true")

    assert _sign_up(client, invite.code, "kim").status_code == 302

    user = User.query.filter_by(username="kim").one()
    assert user.authentik_user_pk == authentik.user_named("kim")["pk"]
    # Not switched, so the account can still sign in with its password.
    assert jellyfin.provider(user.token) == FakeJellyfin.DEFAULT_PROVIDER
    assert jellyfin.passwords[user.token] == PASSWORD


def test_connection_test_warns_when_jellyfin_lacks_the_provider(
    admin_client, authentik, jellyfin, jf_server
):
    data = {
        "url": AK_URL,
        "api_token": authentik.token,
        "jellyfin_ldap_login": "y",
        "jellyfin_auth_provider": DEFAULT_JELLYFIN_LDAP_PROVIDER,
    }
    ok = admin_client.post("/settings/authentik/test", data=data)
    assert b"Connected to Authentik" in ok.data
    assert b"has no sign-in provider" not in ok.data

    jellyfin.providers = [FakeJellyfin.DEFAULT_PROVIDER]
    warned = admin_client.post("/settings/authentik/test", data=data)
    assert b"Jellyfin has no sign-in provider" in warned.data

    # With the switch turned off there is nothing to check.
    data.pop("jellyfin_ldap_login")
    quiet = admin_client.post("/settings/authentik/test", data=data)
    assert b"has no sign-in provider" not in quiet.data


def test_the_migration_tools_have_their_own_page(
    admin_client, ak_config, authentik, jellyfin, jf_server, plex_server
):
    _plex_member(plex_server, "alice")
    assert b"/settings/migration" in admin_client.get("/settings/").data

    settings = admin_client.get("/settings/authentik").data
    assert b'name="api_token"' in settings
    assert b"Plex Members" not in settings

    migration = admin_client.get("/settings/migration").data
    assert b"Plex Members" in migration
    assert b"Existing Jellyfin Accounts" in migration
    assert b'name="api_token"' not in migration


def test_the_migration_page_says_that_authentik_is_off(admin_client, session):
    page = admin_client.get("/settings/migration").data
    assert b"Turn on Authentik under Settings" in page
    assert b'name="member_ids"' not in page
