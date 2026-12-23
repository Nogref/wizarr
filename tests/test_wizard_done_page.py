"""/wizard/complete shows a done page to the invitee.

Before, it sent the invitee to the admin login page. The route still clears
the invitation data from the session and sets the media server cookie, and
the wizard access rules still apply.
"""

import pytest

from app.models import Invitation, MediaServer, Settings
from app.services.invite_code_manager import InviteCodeManager

COOKIE = "wizarr_media_server_url"
WIZARD_KEYS = ("wizard_access", "wizard_server_order", "wizard_bundle_id")


def _invitation(session, code, *, external_url=None, **fields):
    server = MediaServer(
        name="Family Jellyfin",
        server_type="jellyfin",
        url="http://192.168.1.20:8096",
        external_url=external_url,
        api_key="key",
    )
    invitation = Invitation(code=code, **fields)
    invitation.servers.append(server)
    session.add_all([server, invitation])
    session.commit()
    return invitation


def _finish_signup(client, code):
    """Put the session in the state that the last wizard step leaves."""
    with client.session_transaction() as sess:
        sess[InviteCodeManager.STORAGE_KEY] = code
        sess[InviteCodeManager.PRE_WIZARD_COMPLETE_KEY] = True
        sess["wizard_access"] = code
        sess["wizard_server_order"] = ["jellyfin"]
        sess["wizard_bundle_id"] = 1


def _assert_cleared(client):
    with client.session_transaction() as sess:
        assert InviteCodeManager.STORAGE_KEY not in sess
        assert InviteCodeManager.PRE_WIZARD_COMPLETE_KEY not in sess
        for key in WIZARD_KEYS:
            assert key not in sess


def test_done_page_links_to_the_external_url_and_clears_the_session(client, session):
    _invitation(
        session, "DONE0001", external_url="https://watch.example.com", unlimited=True
    )
    _finish_signup(client, "DONE0001")

    response = client.get("/wizard/complete")

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert 'id="wizard-done"' in body
    assert "You're all set" in body
    assert "Setup complete! Welcome to your media server." in body
    assert 'href="https://watch.example.com"' in body
    # One tile for the server, with its name and an "Open <type>" link.
    assert "Family Jellyfin" in body
    assert "Open Jellyfin" in body
    assert "administrator login" not in body
    _assert_cleared(client)
    assert client.get_cookie(COOKIE).value == "https://watch.example.com"


def test_server_without_external_url_gets_no_link(client, session):
    _invitation(session, "DONE0002", unlimited=True)
    _finish_signup(client, "DONE0002")

    response = client.get("/wizard/complete")

    body = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "Family Jellyfin" in body
    assert "Open Jellyfin" not in body
    assert "192.168.1.20" not in body
    assert "Open the app of your media server and sign in." in body
    _assert_cleared(client)
    # The cookie still falls back to the internal URL, as before.
    assert client.get_cookie(COOKIE).value == "http://192.168.1.20:8096"


def test_used_invitation_still_links_its_servers(client, session):
    # The signup used the single-use invitation, so it is no longer valid.
    _invitation(
        session, "DONE0003", external_url="https://watch.example.com", used=True
    )
    _finish_signup(client, "DONE0003")

    response = client.get("/wizard/complete")

    assert response.status_code == 200
    assert 'href="https://watch.example.com"' in response.get_data(as_text=True)
    _assert_cleared(client)


def test_htmx_request_loads_the_done_page_as_a_full_page(client, session):
    _invitation(session, "DONE0004", unlimited=True)
    _finish_signup(client, "DONE0004")

    response = client.get("/wizard/complete", headers={"HX-Request": "true"})

    assert response.status_code == 204
    assert response.headers["HX-Redirect"] == "/wizard/complete"
    # The full page load clears the session, not this request.
    with client.session_transaction() as sess:
        assert sess["wizard_access"] == "DONE0004"


@pytest.mark.parametrize("url", ["javascript:alert(1)", "ftp://files.example.com"])
def test_only_http_external_urls_get_a_link(client, session, url):
    _invitation(session, "DONE0005", external_url=url, unlimited=True)
    _finish_signup(client, "DONE0005")

    body = client.get("/wizard/complete").get_data(as_text=True)

    assert url not in body
    assert "Open Jellyfin" not in body


def test_visitor_without_an_invitation_goes_to_the_help_page(client, session):
    response = client.get("/wizard/complete", follow_redirects=False)

    assert response.status_code == 302
    assert response.location == "/wizard/help"


JELLYFIN_APPS = 'href="https://jellyfin.org/downloads/clients/"'


def _done_page(client, session, code, **settings):
    session.add_all(Settings(key=key, value=value) for key, value in settings.items())
    _invitation(session, code, unlimited=True)
    _finish_signup(client, code)
    return client.get("/wizard/complete").get_data(as_text=True)


def test_done_page_links_to_the_jellyfin_apps_by_default(client, session):
    body = _done_page(client, session, "DONE0006", jellyfin_app_name="Moonfin")

    # A name without a page is not used: the link goes to Jellyfin's own apps.
    assert JELLYFIN_APPS in body
    assert "Get the app" in body
    assert "Moonfin" not in body


def test_done_page_links_to_the_admins_own_jellyfin_app(client, session):
    body = _done_page(
        client,
        session,
        "DONE0007",
        jellyfin_app_url="https://join.example.com/apps/",
        jellyfin_app_name="Moonfin",
    )

    assert 'href="https://join.example.com/apps/"' in body
    assert "Get Moonfin" in body
    assert JELLYFIN_APPS not in body


def test_done_page_ignores_an_unsafe_app_page(client, session):
    body = _done_page(
        client, session, "DONE0008", jellyfin_app_url="javascript:alert(1)"
    )

    assert "javascript:alert" not in body
    assert JELLYFIN_APPS in body


def _save_app_page(client, url):
    return client.post(
        "/settings/general",
        data={
            "server_name": "Wizarr",
            "expiry_action": "delete",
            "jellyfin_app_url": url,
            "jellyfin_app_name": "Moonfin",
        },
        headers={"HX-Request": "true"},
    ).get_data(as_text=True)


def test_general_settings_save_the_jellyfin_app_page(client, session, monkeypatch):
    monkeypatch.setitem(client.application.config, "LOGIN_DISABLED", True)

    def saved():
        row = Settings.query.filter_by(key="jellyfin_app_url").first()
        return row.value if row else None

    assert "starts with http://" in _save_app_page(client, "javascript:alert(1)")
    assert saved() is None

    page = _save_app_page(client, " https://join.example.com/apps/ ")
    assert "https://join.example.com/apps/" in page
    assert " https://join.example.com/apps/ " not in page
    assert saved() == "https://join.example.com/apps/"

    # Empty again: back to Jellyfin's own list of apps
    _save_app_page(client, "")
    assert saved() == ""
