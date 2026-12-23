# app/blueprints/settings/routes.py
import base64
import logging
from typing import Any, cast

from flask import (
    Blueprint,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_babel import _, ngettext
from flask_login import login_required

from app.services import outbound
from app.services.expiry import disable_or_delete_user_if_expired
from app.services.media.service import scan_libraries as scan_media

from ...extensions import db
from ...forms.general import GeneralSettingsForm
from ...models import Library, MediaServer, Settings

settings_bp = Blueprint("settings", __name__, url_prefix="/settings")


def _load_settings() -> dict:
    # Load all rows and build a dict
    settings = {s.key: s.value for s in Settings.query.all()}

    # Convert specific boolean fields from strings to booleans
    boolean_fields = ["allow_downloads", "allow_live_tv", "wizard_acl_enabled"]
    for field in boolean_fields:
        if field in settings and settings[field] is not None:
            settings[field] = str(settings[field]).lower() == "true"

    return settings


def _save_settings(data: dict) -> None:
    """Upsert each key/value in one go."""
    try:
        for key, value in data.items():
            # Convert boolean values to "true"/"false" strings
            if isinstance(value, bool):
                value = "true" if value else "false"

            setting = Settings.query.filter_by(key=key).first()
            if setting:
                setting.value = value
            else:
                setting = Settings()
                setting.key = key
                setting.value = value
                db.session.add(setting)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise


@settings_bp.get("")
@settings_bp.get("/")
@login_required
def page():
    return render_template("settings/index.html")


@settings_bp.route("/scan-libraries", methods=["POST"])
@login_required
def scan_libraries():
    # 1) credentials: prefer form → fallback to DB
    s = {r.key: r.value for r in Settings.query.all()}
    stype = request.form.get("server_type") or s.get("server_type")
    url = request.form.get("server_url") or s.get("server_url")
    key = request.form.get("api_key") or s.get("api_key")

    if stype == "romm" and (not key):
        username = request.form.get("server_username")
        password = request.form.get("server_password")
        if username and password:
            key = base64.b64encode(f"{username}:{password}".encode()).decode()

    if not url or not key:
        missing_fields = []
        if not url:
            missing_fields.append(_("Server URL"))
        if not key:
            missing_fields.append(
                _("API Key") if stype != "romm" else _("Username/Password")
            )

        error_message = _("Missing required fields: {fields}").format(
            fields=", ".join(missing_fields)
        )
        return f"<div class='text-red-500 p-3 border border-red-300 rounded-lg bg-red-50 dark:bg-red-900 dark:border-red-700'><strong>{_('Error')}:</strong> {error_message}</div>"

    if problem := outbound.url_error(url):
        return f"<div class='text-red-500 p-3 border border-red-300 rounded-lg bg-red-50 dark:bg-red-900 dark:border-red-700'><strong>{_('Error')}:</strong> {problem}</div>"

    # 2) fetch upstream libraries
    try:
        raw = scan_media(url=url, token=key, server_type=stype)
        # unify into list of (external_id, display_name)
        items = raw.items() if isinstance(raw, dict) else [(name, name) for name in raw]
    except Exception as exc:
        # The error text can contain text from the upstream reply, so it goes
        # to the log only.
        logging.warning("Library scan failed: %s", exc)
        error_message = _("Library scan failed")
        return f"<div class='text-red-500 p-3 border border-red-300 rounded-lg bg-red-50 dark:bg-red-900 dark:border-red-700'><strong>{_('Error')}:</strong> {error_message}</div>"

    # 3) Replace the rows this legacy route owns and insert fresh ones.
    # Scoped to server_id IS NULL: this route predates multi-server support and
    # creates unbound rows, so an unscoped delete would also destroy libraries
    # belonging to real MediaServers and orphan the invite_libraries rows that
    # reference them.
    Library.query.filter_by(server_id=None).delete()
    db.session.flush()

    # Insert fresh libraries with correct external IDs
    for fid, name in items:
        lib = Library()
        lib.external_id = fid
        lib.name = name
        lib.enabled = True
        db.session.add(lib)
    db.session.commit()

    # 4) render checkboxes off our Library.enabled
    all_libs = Library.query.order_by(Library.name).all()
    return render_template("partials/library_checkboxes.html", libs=all_libs)


@settings_bp.route("/general", methods=["GET", "POST"])
@login_required
def general_settings():
    import os

    current = _load_settings()
    form = GeneralSettingsForm(
        formdata=request.form if request.method == "POST" else None, data=current
    )
    if form.validate_on_submit():
        data = form.data.copy()
        _save_settings(data)
        flash(_("Settings saved successfully!"), "success")
        # Reload settings from database and create a fresh form to display updated values
        current = _load_settings()
        form = GeneralSettingsForm(data=current)

    app_version = os.getenv("APP_VERSION", "dev")

    if request.headers.get("HX-Request"):
        return render_template(
            "settings/general.html", form=form, app_version=app_version
        )
    return redirect(url_for("settings.page"))


@settings_bp.route("/clean-expired-users", methods=["POST"])
@login_required
def clean_expired_users():
    """Manually trigger cleanup of all expired users.

    The response is the result message, which htmx shows under the button.
    """
    try:
        processed_ids = disable_or_delete_user_if_expired()
        count = len(processed_ids)

        if count > 0:
            message = ngettext(
                "Successfully cleaned %(num)d expired user.",
                "Successfully cleaned %(num)d expired users.",
                count,
            )
            tone = "success"
            logging.info("🧹 Manual cleanup: Processed %s expired users.", count)
        else:
            message = _("No expired users found to clean.")
            tone = "info"
    except Exception as exc:
        logging.exception("Failed to clean expired users: %s", exc)
        message = _("Failed to clean expired users: {error}").format(error=str(exc))
        tone = "danger"

    return render_template(
        "_partials/clean_expired_result.html", message=message, tone=tone
    )


# ────────────────────────────────────────────────────────────────────────────
# LDAP Settings Routes (2025-12)
# ────────────────────────────────────────────────────────────────────────────


@settings_bp.route("/ldap", methods=["GET", "POST"])
@login_required
def ldap_settings():
    """LDAP configuration page."""
    from app.forms.ldap import LDAPSettingsForm
    from app.models import LDAPConfiguration, LDAPGroup
    from app.services.ldap.encryption import encrypt_credential

    config = LDAPConfiguration.query.first()
    form = LDAPSettingsForm()

    # Populate admin group choices from synced LDAP groups
    groups = LDAPGroup.query.order_by(LDAPGroup.cn).all()
    group_choices = [("", "-- None --")] + [(g.dn, g.cn) for g in groups]
    form.admin_group_dn.choices = group_choices

    if form.validate_on_submit():
        if not config:
            config = LDAPConfiguration()
            db.session.add(config)

        # Update configuration from form
        config.enabled = form.enabled.data
        config.server_url = form.server_url.data
        config.use_tls = form.use_tls.data
        config.verify_cert = form.verify_cert.data
        config.service_account_dn = form.service_account_dn.data

        # Only update password if provided
        if form.service_account_password.data:
            config.service_account_password_encrypted = encrypt_credential(
                form.service_account_password.data
            )

        config.user_base_dn = form.user_base_dn.data
        config.user_search_filter = form.user_search_filter.data
        config.user_object_class = form.user_object_class.data
        config.user_sync_filter = form.user_sync_filter.data or None
        config.username_attribute = form.username_attribute.data
        config.email_attribute = form.email_attribute.data
        config.group_base_dn = form.group_base_dn.data
        config.group_object_class = form.group_object_class.data
        config.group_member_attribute = form.group_member_attribute.data
        config.allow_admin_bind = form.allow_admin_bind.data
        config.admin_group_dn = form.admin_group_dn.data

        db.session.commit()
        flash(_("LDAP configuration saved successfully"), "success")
        return render_template("settings/ldap.html", form=form, config=config)

    # Populate form with existing config
    if config and request.method == "GET":
        form.enabled.data = config.enabled
        form.server_url.data = config.server_url
        form.use_tls.data = config.use_tls
        form.verify_cert.data = config.verify_cert
        form.service_account_dn.data = config.service_account_dn
        form.user_base_dn.data = config.user_base_dn
        form.user_search_filter.data = config.user_search_filter
        form.user_object_class.data = config.user_object_class
        form.user_sync_filter.data = config.user_sync_filter
        form.username_attribute.data = config.username_attribute
        form.email_attribute.data = config.email_attribute
        form.group_base_dn.data = config.group_base_dn
        form.group_object_class.data = config.group_object_class
        form.group_member_attribute.data = config.group_member_attribute
        form.allow_admin_bind.data = config.allow_admin_bind
        form.admin_group_dn.data = config.admin_group_dn

    return render_template("settings/ldap.html", form=form, config=config)


@settings_bp.route("/ldap/test", methods=["POST"])
@login_required
def test_ldap_connection():
    """Test LDAP connection (HTMX endpoint)."""
    from app.forms.ldap import LDAPSettingsForm
    from app.models import LDAPConfiguration
    from app.services.ldap.client import LDAPClient
    from app.services.ldap.encryption import encrypt_credential

    # Try to get existing config for password fallback
    existing_config = LDAPConfiguration.query.first()

    config = LDAPConfiguration()
    form = LDAPSettingsForm()

    config.enabled = form.enabled.data
    config.server_url = form.server_url.data
    config.use_tls = form.use_tls.data
    config.verify_cert = form.verify_cert.data
    config.service_account_dn = form.service_account_dn.data

    # Use new password if provided, otherwise fall back to existing encrypted password
    if form.service_account_password.data:
        config.service_account_password_encrypted = encrypt_credential(
            form.service_account_password.data
        )
    elif existing_config:
        config.service_account_password_encrypted = (
            existing_config.service_account_password_encrypted
        )

    client = LDAPClient(config)
    success, message = client.test_connection()

    level = "success" if success else "error"
    return render_template("_partials/ldap_alert.html", level=level, message=message)


@settings_bp.route("/ldap/groups/sync", methods=["POST"])
@login_required
def sync_ldap_groups():
    """Synchronize LDAP groups into database (HTMX endpoint)."""
    from app.models import LDAPConfiguration, LDAPGroup
    from app.services.ldap.client import LDAPClient

    config = LDAPConfiguration.query.first()
    if not config or not config.enabled:
        return render_template(
            "_partials/ldap_alert.html",
            level="error",
            message=_("LDAP not configured or disabled"),
        )

    client = LDAPClient(config)
    groups = client.search_groups()

    if not groups:
        return render_template(
            "_partials/ldap_alert.html",
            level="warning",
            message=_("No groups found in LDAP"),
        )

    # Collect DNs from LDAP for stale detection
    ldap_dns = {g["dn"] for g in groups}

    # Remove stale groups no longer in LDAP
    stale_groups = LDAPGroup.query.filter(~LDAPGroup.dn.in_(ldap_dns)).all()
    for stale in stale_groups:
        db.session.delete(stale)

    # Upsert groups from LDAP
    synced_count = 0
    for group_data in groups:
        existing = LDAPGroup.query.filter_by(dn=group_data["dn"]).first()
        if existing:
            existing.cn = group_data["cn"]
            existing.description = group_data.get("description")
        else:
            group = LDAPGroup(
                dn=group_data["dn"],
                cn=group_data["cn"],
                description=group_data.get("description"),
            )
            db.session.add(group)
            synced_count += 1

    db.session.commit()

    # Get updated groups for admin dropdown (OOB swap)
    all_groups = LDAPGroup.query.order_by(LDAPGroup.cn).all()

    return render_template(
        "_partials/ldap_group_sync_result.html",
        synced_count=synced_count,
        total_count=len(groups),
        groups=all_groups,
    )


@settings_bp.route("/ldap/users/sync-all", methods=["POST"])
@login_required
def sync_all_ldap_users():
    """Automatically sync all users from LDAP and show unified user list.

    This imports all new LDAP users that don't exist in Wizarr yet,
    then returns the updated unified user list.
    """
    from app.models import LDAPConfiguration
    from app.services.ldap.user_sync import (
        find_local_user,
        import_ldap_user,
        list_ldap_users,
    )

    ldap_config = LDAPConfiguration.query.filter_by(enabled=True).first()
    if not ldap_config:
        return render_template(
            "_partials/ldap_alert.html",
            level="error",
            message=_("LDAP is not configured"),
        )

    # Get all LDAP users. On failure, result is the error message.
    success, result = list_ldap_users()
    if not success or isinstance(result, str):
        return render_template(
            "_partials/ldap_alert.html",
            level="error",
            message=_("Failed to list LDAP users: %(error)s", error=result),
        )

    ldap_users = result

    # Import each user that doesn't exist yet
    imported_count = 0
    skipped_count = 0
    errors: list[str] = []

    for ldap_user in ldap_users:
        username = ldap_user["username"]

        # Check if user already exists
        existing = find_local_user(username)
        if existing:
            skipped_count += 1
            continue

        # Import the user
        import_success, import_msg = import_ldap_user(username)
        if import_success:
            imported_count += 1
        else:
            errors.append(f"{username}: {import_msg}")

    return render_template(
        "_partials/ldap_user_sync_result.html",
        imported_count=imported_count,
        skipped_count=skipped_count,
        errors=errors,
    )


# ────────────────────────────────────────────────────────────────────────────
# Authentik Settings Routes
# ────────────────────────────────────────────────────────────────────────────


def _authentik_page(
    form,
    config,
    *,
    groups_error: str | None = None,
    bulk=None,
    notice=None,
    plex_choices: dict | None = None,
):
    """Render the Authentik page with its group choices and member lists.

    ``plex_choices`` keeps the Plex Members form's servers, expiry and
    bundle after it was sent.
    """
    from app.forms.authentik import LinkedInvitesForm, PlexMemberInvitesForm
    from app.models import WizardBundle
    from app.services.authentik.linking import (
        linkable_jellyfin_accounts,
        member_logins,
        pending_linked_invites,
        plex_members_to_invite,
    )

    jellyfin_servers = (
        MediaServer.query.filter_by(server_type="jellyfin")
        .order_by(MediaServer.name)
        .all()
    )
    bulk_form = LinkedInvitesForm(formdata=None)
    bulk_form.server_id.choices = [(s.id, s.name) for s in jellyfin_servers]
    plex_form = PlexMemberInvitesForm(formdata=None)
    plex_form.jellyfin_server_id.choices = [(s.id, s.name) for s in jellyfin_servers]
    bundles = WizardBundle.query.order_by(WizardBundle.name).all()
    plex_form.wizard_bundle_id.choices = [("", _("Automatic"))] + [
        (str(b.id), b.name) for b in bundles
    ]
    audiobookshelf_servers = (
        MediaServer.query.filter_by(server_type="audiobookshelf")
        .order_by(MediaServer.name)
        .all()
    )
    plex_form.audiobookshelf_server_id.choices = [("", _("No, Jellyfin only"))] + [
        (str(s.id), s.name) for s in audiobookshelf_servers
    ]
    for field, value in (plex_choices or {}).items():
        getattr(plex_form, field).data = value
    enabled = bool(config and config.enabled)
    linkable = linkable_jellyfin_accounts() if enabled else []
    plex_members = plex_members_to_invite() if enabled else []
    # Members who already have an Authentik login keep it (and its name)
    logins = member_logins(plex_members)
    return render_template(
        "settings/authentik.html",
        form=form,
        config=config,
        groups_error=groups_error,
        bulk_form=bulk_form,
        plex_form=plex_form,
        bundles=bundles,
        audiobookshelf_servers=audiobookshelf_servers,
        plex_members=plex_members,
        linkable=linkable,
        logins=logins,
        pending=pending_linked_invites(),
        bulk=bulk,
        notice=notice,
        invite_base=request.host_url.rstrip("/"),
    )


def _load_authentik_groups(form, config) -> str | None:
    """Fill the group choices from Authentik. Returns an error, or None."""
    from app.services.authentik.client import AuthentikClient, AuthentikError

    saved = [str(pk) for pk in (config.group_pks or [])] if config else []
    form.group_pks.choices = [(pk, pk) for pk in saved]
    if not config or not config.api_token_encrypted:
        return None
    try:
        groups = AuthentikClient.from_config(config).list_groups()
    except AuthentikError as exc:
        return str(exc)
    form.group_pks.choices = [(g["pk"], g["name"]) for g in groups]
    # Keep saved groups that Authentik no longer lists visible, so a save
    # does not drop them silently.
    known = {g["pk"] for g in groups}
    form.group_pks.choices += [
        (pk, f"{pk} (not found)") for pk in saved if pk not in known
    ]
    return None


@settings_bp.route("/authentik", methods=["GET", "POST"])
@login_required
def authentik_settings():
    """Authentik configuration page."""
    from app.forms.authentik import AuthentikSettingsForm
    from app.models import AuthentikConfiguration
    from app.services.ldap.encryption import encrypt_credential

    config = AuthentikConfiguration.query.first()
    form = AuthentikSettingsForm()
    groups_error = _load_authentik_groups(form, config)

    if form.validate_on_submit():
        if not form.api_token.data and not (config and config.api_token_encrypted):
            form.api_token.errors = cast(Any, [_("Enter the API token.")])
            return _authentik_page(form, config, groups_error=groups_error)
        if not config:
            config = AuthentikConfiguration(url=form.url.data)
            db.session.add(config)

        config.enabled = form.enabled.data
        config.url = form.url.data.rstrip("/")
        config.verify_cert = form.verify_cert.data
        if form.api_token.data:
            config.api_token_encrypted = encrypt_credential(form.api_token.data)
        config.user_type = form.user_type.data
        config.user_path = form.user_path.data
        config.group_pks = list(form.group_pks.data or [])
        config.jellyfin_ldap_login = form.jellyfin_ldap_login.data
        config.jellyfin_auth_provider = form.jellyfin_auth_provider.data
        db.session.commit()
        groups_error = _load_authentik_groups(form, config)
        return _authentik_page(
            form,
            config,
            groups_error=groups_error,
            notice=("success", _("Authentik settings saved")),
        )

    if config and request.method == "GET":
        form.enabled.data = config.enabled
        form.url.data = config.url
        form.verify_cert.data = config.verify_cert
        form.user_type.data = config.user_type
        form.user_path.data = config.user_path
        form.group_pks.data = [str(pk) for pk in (config.group_pks or [])]
        form.jellyfin_ldap_login.data = config.jellyfin_ldap_login
        form.jellyfin_auth_provider.data = config.jellyfin_auth_provider

    return _authentik_page(form, config, groups_error=groups_error)


@settings_bp.route("/authentik/test", methods=["POST"])
@login_required
def test_authentik_connection():
    """Check the Authentik URL and token in the form (HTMX endpoint)."""
    from app.models import AuthentikConfiguration
    from app.services.authentik.client import AuthentikClient
    from app.services.ldap.encryption import decrypt_credential

    url = (request.form.get("url") or "").strip()
    token = request.form.get("api_token") or ""
    if not token:
        existing = AuthentikConfiguration.query.first()
        if existing and existing.api_token_encrypted:
            token = decrypt_credential(existing.api_token_encrypted)
    if not url or not token:
        return render_template(
            "_partials/ldap_alert.html",
            level="error",
            message=_("Enter the Authentik URL and an API token."),
        )
    if problem := outbound.url_error(url):
        return render_template(
            "_partials/ldap_alert.html", level="error", message=problem
        )

    client = AuthentikClient(
        url, token, verify_cert=bool(request.form.get("verify_cert"))
    )
    ok, message = client.check_connection()
    html = render_template(
        "_partials/ldap_alert.html", level="success" if ok else "error", message=message
    )
    # Switching to a provider Jellyfin lacks would lock people out, so say so
    # here, before the first signup.
    provider = (request.form.get("jellyfin_auth_provider") or "").strip()
    if request.form.get("jellyfin_ldap_login") and provider:
        for warning in _jellyfin_provider_warnings(provider):
            html += render_template(
                "_partials/ldap_alert.html", level="warning", message=warning
            )
    return html


def _jellyfin_provider_warnings(provider: str) -> list[str]:
    """A message for each Jellyfin server that lacks this auth provider."""
    from app.services.authentik.signup import jellyfin_auth_providers
    from app.services.media.service import get_client_for_media_server

    warnings: list[str] = []
    servers = MediaServer.query.filter_by(server_type="jellyfin").order_by(
        MediaServer.name
    )
    for server in servers:
        try:
            providers = jellyfin_auth_providers(get_client_for_media_server(server))
        except Exception as exc:
            logging.warning("Cannot list auth providers of %s: %s", server.name, exc)
            warnings.append(
                _(
                    "Could not check the sign-in providers of %(server)s.",
                    server=server.name,
                )
            )
            continue
        if provider not in providers:
            warnings.append(
                _(
                    "%(server)s has no sign-in provider %(provider)s. Install and "
                    "turn on the Jellyfin LDAP-Auth plugin there; until then new "
                    "accounts keep their Jellyfin password.",
                    server=server.name,
                    provider=provider,
                )
            )
    return warnings


@settings_bp.route("/authentik/linked-invites", methods=["POST"])
@login_required
def create_linked_invites():
    """Make one invite per existing Jellyfin account of a server."""
    from app.forms.authentik import AuthentikSettingsForm
    from app.models import AuthentikConfiguration
    from app.services.authentik.linking import create_linked_invites as make_invites

    config = AuthentikConfiguration.active()
    form = AuthentikSettingsForm(formdata=None, obj=config)
    if config:
        form.group_pks.data = [str(pk) for pk in (config.group_pks or [])]
    groups_error = _load_authentik_groups(form, config)
    if not config:
        return _authentik_page(
            form,
            config,
            groups_error=groups_error,
            notice=("error", _("Turn on Authentik first.")),
        )

    server = db.session.get(MediaServer, request.form.get("server_id", type=int))
    if not server or server.server_type != "jellyfin":
        return _authentik_page(
            form,
            config,
            groups_error=groups_error,
            notice=("error", _("Choose a Jellyfin server.")),
        )

    expires = request.form.get("expires", "month")
    if expires not in ("week", "month", "never"):
        expires = "month"
    try:
        made = make_invites(server, expires)
    except ValueError as exc:
        db.session.rollback()
        return _authentik_page(
            form, config, groups_error=groups_error, notice=("error", str(exc))
        )

    logging.info("Created %d linked invites for server %s", len(made), server.name)
    notice = (
        None
        if made
        else (
            "info",
            _("Every account on this server already has a login or an invite."),
        )
    )
    return _authentik_page(
        form, config, groups_error=groups_error, bulk=made, notice=notice
    )


@settings_bp.route("/authentik/plex-member-invites", methods=["POST"])
@login_required
def create_plex_member_invites():
    """Make one invite per Plex member (Jellyfin, optionally Audiobookshelf)."""
    from app.forms.authentik import AuthentikSettingsForm
    from app.models import AuthentikConfiguration, WizardBundle
    from app.services.authentik.linking import (
        create_plex_member_invites as make_invites,
    )

    config = AuthentikConfiguration.active()
    form = AuthentikSettingsForm(formdata=None, obj=config)
    if config:
        form.group_pks.data = [str(pk) for pk in (config.group_pks or [])]
    groups_error = _load_authentik_groups(form, config)

    expires = request.form.get("expires", "month")
    if expires not in ("week", "month", "never"):
        expires = "month"
    bundle_value = (request.form.get("wizard_bundle_id") or "").strip()
    abs_value = (request.form.get("audiobookshelf_server_id") or "").strip()
    # Keep the admin's choices on the page that comes back
    choices = {
        "jellyfin_server_id": request.form.get("jellyfin_server_id", type=int),
        "expires": expires,
        "wizard_bundle_id": bundle_value,
        "audiobookshelf_server_id": abs_value,
    }

    def page(notice=None, bulk=None):
        return _authentik_page(
            form,
            config,
            groups_error=groups_error,
            notice=notice,
            bulk=bulk,
            plex_choices=choices,
        )

    if not config:
        return page(notice=("error", _("Turn on Authentik first.")))
    jellyfin = db.session.get(
        MediaServer, request.form.get("jellyfin_server_id", type=int)
    )
    if not jellyfin or jellyfin.server_type != "jellyfin":
        return page(notice=("error", _("Choose a Jellyfin server.")))
    member_ids = [
        int(v) for v in request.form.getlist("member_ids") if str(v).isdigit()
    ]
    if not member_ids:
        return page(notice=("error", _("Select at least one Plex member.")))

    bundle_id: int | None = None
    if bundle_value:
        bundle = (
            db.session.get(WizardBundle, int(bundle_value))
            if bundle_value.isdigit()
            else None
        )
        if bundle is None:
            choices["wizard_bundle_id"] = ""
            return page(notice=("error", _("That wizard bundle no longer exists.")))
        bundle_id = bundle.id

    audiobookshelf = None
    if abs_value:
        audiobookshelf = (
            db.session.get(MediaServer, int(abs_value)) if abs_value.isdigit() else None
        )
        if audiobookshelf is None or audiobookshelf.server_type != "audiobookshelf":
            choices["audiobookshelf_server_id"] = ""
            return page(
                notice=("error", _("That Audiobookshelf server no longer exists."))
            )

    made, skipped = make_invites(
        member_ids, jellyfin, expires, bundle_id, audiobookshelf
    )

    logging.info(
        "Created %d invites for Plex members (%d skipped, bundle %s, %s)",
        len(made),
        len(skipped),
        bundle_id or "automatic",
        audiobookshelf.name if audiobookshelf else "Jellyfin only",
    )
    messages = []
    if skipped:
        messages.append(_("No invite for: %(names)s", names="; ".join(skipped)))
    jellyfin_only = [invite.username for invite in made if invite.note]
    if jellyfin_only and audiobookshelf:
        messages.append(
            _(
                "Jellyfin only, because they are on %(server)s already: %(names)s",
                server=audiobookshelf.name,
                names=", ".join(jellyfin_only),
            )
        )
    notice = None
    if messages:
        level = "info"
        if skipped:
            level = "warning" if made else "error"
        notice = (level, " ".join(messages))
    return page(bulk=made, notice=notice)
