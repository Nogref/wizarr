"""Aurral: a media server type built on the Navidrome client.

FakeAurral answers the calls that the real client makes: the Subsonic API
(POST /rest/<method>, with the admin API key in the form body) and the REST
API (/api/users, with the X-Api-Key header). It behaves like Aurral where it
matters: usernames are stored in lower case, passwords need 8 characters,
duplicate names are refused, and only an admin's key may manage users.
"""

from __future__ import annotations

from typing import Any

import pytest
import requests

import tests.test_authentik_integration as ak
from app.extensions import db
from app.models import MediaServer, User
from app.services.media.aurral import AurralClient
from app.services.media.service import (
    delete_user,
    disable_user,
    enable_user,
    server_type_choices,
)

ak_config = ak.ak_config
authentik = ak.authentik
jellyfin = ak.jellyfin
jf_server = ak.jf_server
plex_server = ak.plex_server

ADMIN_KEY = "aurral-admin-key"
USER_KEY = "aurral-user-key"
PASSWORD = ak.PASSWORD


class FakeResponse:
    def __init__(self, status: int, body: Any):
        self.status_code = status
        self._body = body
        self.text = str(body)

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)


class FakeAurral:
    def __init__(self):
        self.users: dict[int, dict[str, Any]] = {
            1: {"id": 1, "username": "admin", "role": "admin", "status": "active"}
        }
        self.passwords: dict[int, str] = {}
        self._next = 2
        self.calls: list[tuple[str, str, dict]] = []

    def named(self, username: str) -> dict[str, Any]:
        return next(u for u in self.users.values() if u["username"] == username)

    def _role_of(self, key: str | None) -> str | None:
        return {ADMIN_KEY: "admin", USER_KEY: "user"}.get(key or "")

    def subsonic(self, method: str, data: dict) -> FakeResponse:
        if self._role_of(data.get("apiKey")) is None:
            return FakeResponse(
                200,
                {
                    "subsonic-response": {
                        "status": "failed",
                        "error": {"code": 44, "message": "Invalid API key"},
                    }
                },
            )
        body: dict[str, Any] = {"status": "ok", "version": "1.16.1"}
        if method == "getMusicFolders":
            body["musicFolders"] = {"musicFolder": [{"id": 1, "name": "Aurral"}]}
        elif method == "getNowPlaying":
            body["nowPlaying"] = {"entry": []}
        elif method != "ping":
            body = {"status": "failed", "error": {"code": 0, "message": "Unsupported"}}
        return FakeResponse(200, {"subsonic-response": body})

    def rest(self, method: str, path: str, key: str | None, body: dict | None):
        role = self._role_of(key)
        if role is None:
            return FakeResponse(401, {"error": "Unauthorized"})
        if role != "admin":
            return FakeResponse(403, {"error": "Forbidden"})
        if path == "/api/users" and method == "GET":
            return FakeResponse(200, list(self.users.values()))
        if path == "/api/users" and method == "POST":
            name = (body or {}).get("username", "").strip()
            password = (body or {}).get("password", "")
            if not name or not password:
                return FakeResponse(400, {"error": "Username and password required"})
            if any(u["username"] == name.lower() for u in self.users.values()):
                return FakeResponse(409, {"error": "Username already exists"})
            if len(password) < 8:
                return FakeResponse(
                    400, {"error": "Password must be at least 8 characters long"}
                )
            uid = self._next
            self._next += 1
            self.users[uid] = {
                "id": uid,
                "username": name.lower(),
                "role": (body or {}).get("role", "user"),
                "status": "active",
            }
            self.passwords[uid] = password
            return FakeResponse(201, {"id": uid, "username": name})
        uid = int(path.rsplit("/", 1)[1])
        if uid not in self.users:
            return FakeResponse(404, {"error": "User not found"})
        if method == "PATCH":
            self.users[uid].update(body or {})
            return FakeResponse(200, self.users[uid])
        if method == "DELETE":
            del self.users[uid]
            return FakeResponse(200, {"success": True})
        raise AssertionError(f"unexpected {method} {path}")

    def request(self, client, method: str, path: str, **kwargs):
        headers = {**client._headers(), **kwargs.get("headers", {})}
        self.calls.append((method, path, kwargs))
        if path.startswith("/rest/"):
            assert method == "POST", "Subsonic calls must keep the key out of the URL"
            response = self.subsonic(path.split("/")[-1], kwargs.get("data") or {})
        else:
            response = self.rest(
                method, path, headers.get("X-Api-Key"), kwargs.get("json")
            )
        response.raise_for_status()
        return response


@pytest.fixture
def aurral(monkeypatch):
    fake = FakeAurral()
    monkeypatch.setattr(
        AurralClient,
        "_request",
        lambda self, method, path, **kw: fake.request(self, method, path, **kw),
    )
    return fake


@pytest.fixture
def aurral_server(aurral):
    server = MediaServer(
        name="Aurral",
        server_type="aurral",
        url="http://aurral.local",
        api_key=ADMIN_KEY,
        verified=True,
    )
    db.session.add(server)
    db.session.commit()
    return server


def _account(username: str) -> User:
    return (
        User.query.join(MediaServer)
        .filter(MediaServer.server_type == "aurral", User.username == username)
        .one()
    )


# ─── The server type ────────────────────────────────────────────────────────


def test_aurral_is_a_server_type():
    assert ("aurral", "Aurral") in server_type_choices()


def test_connection_check_needs_an_admin_key(monkeypatch, aurral):
    from app.services import outbound

    def fake_post(url, data=None, **_kw):
        assert "apiKey" not in url
        return aurral.subsonic(url.rsplit("/", 1)[1], data or {})

    def fake_get(url, headers=None, **_kw):
        return aurral.rest("GET", "/api/users", (headers or {}).get("X-Api-Key"), None)

    monkeypatch.setattr(outbound, "post", fake_post)
    monkeypatch.setattr(outbound, "get", fake_get)

    assert AurralClient.check_connection("http://aurral.local", ADMIN_KEY) == (True, "")
    ok, message = AurralClient.check_connection("http://aurral.local", USER_KEY)
    assert not ok and "admin" in message
    ok, _message = AurralClient.check_connection("http://aurral.local", "wrong")
    assert not ok


def test_libraries_come_from_the_subsonic_api(aurral_server):
    client = AurralClient(media_server=aurral_server)
    assert client.libraries() == {"1": "Aurral"}
    assert client.now_playing() == []


def test_expired_aurral_users_can_be_disabled():
    from app.services.expiry import get_server_disable_capabilities

    assert get_server_disable_capabilities()["aurral"] is True


# ─── Signup ─────────────────────────────────────────────────────────────────


def test_signup_makes_the_authentik_login_and_the_aurral_account(
    client, ak_config, authentik, aurral, aurral_server
):
    invite = ak._invite(aurral_server, create_authentik_user="true")

    response = ak._sign_up(client, invite.code, "Zoe", email="zoe@example.com")

    assert response.status_code == 302
    ak_user = authentik.user_named("Zoe")
    remote = aurral.named("zoe")  # Aurral stores names in lower case
    # One password for Authentik, Aurral and Subsonic apps
    assert authentik.passwords[ak_user["pk"]] == PASSWORD
    assert aurral.passwords[remote["id"]] == PASSWORD
    row = User.query.filter_by(server_id=aurral_server.id, username="Zoe").one()
    assert row.token == str(remote["id"])
    assert row.authentik_user_pk == ak_user["pk"]


def test_jellyfin_and_aurral_share_one_login(
    client, ak_config, authentik, jellyfin, jf_server, aurral, aurral_server
):
    from werkzeug.datastructures import MultiDict

    from app.services.invites import create_invite

    invite = create_invite(
        MultiDict(
            [
                ("server_ids", str(jf_server.id)),
                ("server_ids", str(aurral_server.id)),
                ("expires", "month"),
                ("create_authentik_user", "true"),
            ]
        )
    )

    assert ak._sign_up(client, invite.code, "kim").status_code == 302

    pk = authentik.user_named("kim")["pk"]
    rows = User.query.filter_by(username="kim").all()
    assert sorted(r.server.server_type for r in rows) == ["aurral", "jellyfin"]
    assert {r.authentik_user_pk for r in rows} == {pk}


def test_a_taken_aurral_name_is_reported(
    client, ak_config, authentik, aurral, aurral_server
):
    aurral.users[9] = {"id": 9, "username": "zoe", "role": "user", "status": "active"}
    invite = ak._invite(aurral_server, create_authentik_user="true")

    response = ak._sign_up(client, invite.code, "zoe", email="zoe@example.com")

    assert response.status_code == 200
    assert b"Username already exists" in response.data
    assert authentik.users == {}  # the login was removed again
    assert User.query.filter_by(server_id=aurral_server.id).count() == 0


def test_reusing_a_login_for_aurral_asks_for_a_password(
    client, ak_config, authentik, jellyfin, jf_server, aurral, aurral_server
):
    first = ak._invite(jf_server, create_authentik_user="true")
    assert (
        ak._sign_up(client, first.code, "kim", email="kim@example.com").status_code
        == 302
    )
    pk = authentik.user_named("kim")["pk"]
    kim = User.query.filter_by(server_id=jf_server.id, username="kim").one()

    invite = ak._invite(aurral_server, link_user_id=str(kim.id))
    page = client.get(f"/j/{invite.code}").data
    assert b"You already have a login with this username" in page
    assert b'name="password"' in page  # Aurral needs a password they know

    response = client.post(
        "/invitation/process",
        data={
            "code": invite.code,
            "username": "x",
            "email": "kim@example.com",
            "password": "Aurral-Pass1",
            "confirm_password": "Aurral-Pass1",
        },
    )

    assert response.status_code == 302
    assert len(authentik.users) == 1
    assert authentik.passwords[pk] == PASSWORD  # the login keeps its password
    remote = aurral.named("kim")
    assert aurral.passwords[remote["id"]] == "Aurral-Pass1"
    assert _account("kim").authentik_user_pk == pk


# ─── Users ──────────────────────────────────────────────────────────────────


def test_user_sync_matches_by_id(aurral, aurral_server):
    db.session.add_all(
        [
            User(
                token="2",
                username="Zoe",
                email="zoe@x",
                code="c",
                server_id=aurral_server.id,
            ),
            User(
                token="3",
                username="gone",
                email="g@x",
                code="c",
                server_id=aurral_server.id,
            ),
        ]
    )
    db.session.commit()
    aurral.users[2] = {"id": 2, "username": "zoe", "role": "user", "status": "disabled"}

    users = AurralClient(media_server=aurral_server).list_users()

    by_token = {u.token: u for u in users}
    assert set(by_token) == {"1", "2"}  # admin imported, "gone" removed
    assert by_token["2"].email == "zoe@x"  # the same row, not a new one
    assert by_token["2"].username == "zoe"
    assert by_token["2"].is_disabled is True
    assert by_token["1"].is_admin is True


def test_disable_enable_and_delete(aurral, aurral_server):
    created = AurralClient(media_server=aurral_server).create_user("pat", "Long-pass1")
    row = User(
        token=created, username="pat", email="p@x", code="c", server_id=aurral_server.id
    )
    db.session.add(row)
    db.session.commit()
    uid = int(created)

    assert disable_user(row.id)
    assert aurral.users[uid]["status"] == "disabled"
    assert enable_user(row.id)
    assert aurral.users[uid]["status"] == "active"
    delete_user(row.id)
    assert uid not in aurral.users
    assert db.session.get(User, row.id) is None


def _row(server, token, username):
    row = User(
        token=token,
        username=username,
        email="empty",
        code="KEEPME",
        server_id=server.id,
    )
    db.session.add(row)
    db.session.commit()
    return row.id


def test_sync_keeps_a_user_named_like_their_id(aurral, aurral_server):
    """Navidrome's step for old rows (token == username) must not run here."""
    aurral.users[7] = {"id": 7, "username": "7", "role": "user", "status": "active"}
    row_id = _row(aurral_server, "7", "7")

    AurralClient(media_server=aurral_server).list_users()

    row = db.session.get(User, row_id)
    assert row is not None
    assert row.code == "KEEPME"


def test_an_invalid_user_list_deletes_nobody(aurral, aurral_server, monkeypatch):
    row_id = _row(aurral_server, "9", "nina")
    client = AurralClient(media_server=aurral_server)
    monkeypatch.setattr(
        client, "_api", lambda *_a, **_k: FakeResponse(200, {"error": "busy"})
    )

    client.list_users()

    assert client.remote_errors == 1
    assert db.session.get(User, row_id) is not None


def test_artwork_is_signed_with_the_api_key(aurral_server):
    from app.services.image_proxy import ImageProxyService

    url = f"{aurral_server.url}/rest/getCoverArt?id=1"
    params = ImageProxyService.get_server_params(aurral_server.id, url)
    assert params == {"apiKey": ADMIN_KEY}
