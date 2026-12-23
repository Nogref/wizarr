"""Authentik logins for invites that include Audiobookshelf.

Audiobookshelf signs people in through Authentik with OpenID Connect, and
links an existing ABS user on the first sign-in when "Match existing users
by" is set to username. So the ABS account must carry the same username (and
email) as the Authentik user. Nothing on the ABS account is switched.

FakeAbs answers the Audiobookshelf REST calls that the real client makes.
"""

from __future__ import annotations

from typing import Any

import pytest

import tests.test_authentik_integration as authentik_tests
import tests.test_invite_password_step as plex_step_tests
from app.extensions import db
from app.models import DEFAULT_JELLYFIN_LDAP_PROVIDER, MediaServer, User
from app.services.media.audiobookshelf import AudiobookshelfClient
from app.services.media.service import delete_user

# Fixtures shared with the other Authentik tests
ak_config = authentik_tests.ak_config
authentik = authentik_tests.authentik
jellyfin = authentik_tests.jellyfin
jf_server = authentik_tests.jf_server
fake_plex = plex_step_tests.fake_plex
media_client = plex_step_tests.media_client

PASSWORD = authentik_tests.PASSWORD
_invite = authentik_tests._invite
_sign_up = authentik_tests._sign_up


class AbsResponse(authentik_tests.FakeResponse):
    text = ""

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeAbs:
    """In-memory Audiobookshelf users, served to the real client."""

    def __init__(self):
        self.users: dict[str, dict[str, Any]] = {}
        self.fail_create = False
        self._next = 1

    def get(self, _client, path, **_kw):
        user = self.users.get(path.rsplit("/", 1)[1])
        return AbsResponse(200, user) if user else AbsResponse(404, {})

    def post(self, _client, path, json=None, **_kw):
        assert path == "/api/users", path
        if self.fail_create:
            return AbsResponse(500, {"error": "ABS is down"})
        uid = f"abs{self._next:03d}"
        self._next += 1
        self.users[uid] = {"id": uid, **(json or {})}
        return AbsResponse(200, {"user": self.users[uid]})

    def patch(self, _client, path, json=None, **_kw):
        self.users[path.rsplit("/", 1)[1]].update(json or {})
        return AbsResponse(200, {})

    def delete(self, _client, path, **_kw):
        self.users.pop(path.rsplit("/", 1)[1], None)
        return AbsResponse(200, {})

    def named(self, username: str) -> dict[str, Any]:
        return next(u for u in self.users.values() if u["username"] == username)


@pytest.fixture
def abs_server(monkeypatch):
    fake = FakeAbs()
    for name in ("get", "post", "patch", "delete"):
        method = getattr(fake, name)
        monkeypatch.setattr(
            AudiobookshelfClient,
            name,
            lambda self, *a, _method=method, **kw: _method(self, *a, **kw),
        )
    server = MediaServer(
        name="Audiobookshelf",
        server_type="audiobookshelf",
        url="http://abs.local",
        api_key="abs-key",
        verified=True,
    )
    db.session.add(server)
    db.session.commit()
    server.fake = fake  # type: ignore[attr-defined]
    return server


def _abs_row(username: str) -> User:
    return (
        User.query.join(MediaServer)
        .filter(MediaServer.server_type == "audiobookshelf", User.username == username)
        .one()
    )


def test_abs_signup_creates_the_authentik_login(
    client, ak_config, authentik, abs_server
):
    invite = _invite(abs_server, create_authentik_user="true")

    response = _sign_up(client, invite.code, "zoe", email="zoe@example.com")

    assert response.status_code == 302
    ak_user = authentik.user_named("zoe")
    assert ak_user["email"] == "zoe@example.com"
    assert authentik.passwords[ak_user["pk"]] == PASSWORD
    assert authentik.groups[authentik_tests.GROUP_JELLYFIN]["users"] == [ak_user["pk"]]
    # The ABS account has the same name and email, for ABS's OpenID matching.
    abs_user = abs_server.fake.named("zoe")
    assert abs_user["email"] == "zoe@example.com"
    assert _abs_row("zoe").authentik_user_pk == ak_user["pk"]


def test_abs_signup_without_the_option_makes_no_login(
    client, ak_config, authentik, abs_server
):
    invite = _invite(abs_server)
    assert _sign_up(client, invite.code, "zoe").status_code == 302
    assert authentik.users == {}
    assert _abs_row("zoe").authentik_user_pk is None


def test_jellyfin_and_abs_signup_share_one_login(
    client, ak_config, authentik, jellyfin, jf_server, abs_server
):
    from werkzeug.datastructures import MultiDict

    from app.services.invites import create_invite

    invite = create_invite(
        MultiDict(
            [
                ("server_ids", str(jf_server.id)),
                ("server_ids", str(abs_server.id)),
                ("expires", "month"),
                ("create_authentik_user", "true"),
            ]
        )
    )

    assert _sign_up(client, invite.code, "yan").status_code == 302

    assert len(authentik.users) == 1
    pk = authentik.user_named("yan")["pk"]
    rows = User.query.filter_by(username="yan").all()
    assert sorted(r.server.server_type for r in rows) == ["audiobookshelf", "jellyfin"]
    assert {r.authentik_user_pk for r in rows} == {pk}
    jf_row = next(r for r in rows if r.server.server_type == "jellyfin")
    assert jellyfin.provider(jf_row.token) == DEFAULT_JELLYFIN_LDAP_PROVIDER

    # Removing the ABS account keeps the login: the Jellyfin account uses it.
    delete_user(next(r for r in rows if r is not jf_row).id)
    assert authentik.users[pk]["is_active"] is True
    delete_user(jf_row.id)
    assert authentik.users[pk]["is_active"] is False


def test_failed_abs_account_removes_the_login_and_a_retry_works(
    client, ak_config, authentik, abs_server
):
    invite = _invite(abs_server, create_authentik_user="true")
    abs_server.fake.fail_create = True

    assert _sign_up(client, invite.code, "zoe").status_code == 200
    assert authentik.users == {}

    abs_server.fake.fail_create = False
    assert _sign_up(client, invite.code, "zoe").status_code == 302
    assert authentik.user_named("zoe") is not None


def test_deleting_the_abs_account_turns_the_login_off(
    client, ak_config, authentik, abs_server
):
    invite = _invite(abs_server, create_authentik_user="true")
    _sign_up(client, invite.code, "zoe")
    pk = authentik.user_named("zoe")["pk"]

    delete_user(_abs_row("zoe").id)

    assert authentik.users[pk]["is_active"] is False


def test_plex_and_abs_password_step_creates_the_login(
    client, session, fake_plex, media_client, ak_config, authentik
):
    invitation = plex_step_tests._mixed_invite(
        session, "AKABS1", extra=("audiobookshelf",)
    )
    invitation.create_authentik_user = True
    db.session.commit()
    media_client.apply_invite_libraries = lambda *_args: None
    plex_step_tests._plex_step(client, "AKABS1")

    response = client.post("/j/AKABS1/password", data=plex_step_tests.PASSWORD)

    assert response.status_code == 302
    ak_user = authentik.user_named("alice")
    assert ak_user["email"] == "alice@example.com"
    abs_row = _abs_row("alice")
    assert abs_row.authentik_user_pk == ak_user["pk"]
