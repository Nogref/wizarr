from flask_babel import lazy_gettext as _l
from flask_wtf import FlaskForm
from wtforms import (
    BooleanField,
    PasswordField,
    SelectField,
    SelectMultipleField,
    StringField,
)
from wtforms.validators import DataRequired, Optional, Regexp

from app.forms.validators import strip_filter
from app.models import DEFAULT_JELLYFIN_LDAP_PROVIDER
from app.services.outbound import OutboundURL


class AuthentikSettingsForm(FlaskForm):
    """Settings for creating invitees' logins in Authentik."""

    enabled = BooleanField(_l("Enable Authentik"), default=False)
    url = StringField(
        _l("Authentik URL"),
        filters=[strip_filter],
        validators=[DataRequired(), OutboundURL()],
        render_kw={"placeholder": "https://auth.example.com"},
    )
    api_token = PasswordField(_l("API Token"), validators=[Optional()])
    verify_cert = BooleanField(_l("Verify Certificate"), default=True)

    user_type = SelectField(
        _l("User Type"),
        choices=[
            ("external", _l("External (friends and family)")),
            ("internal", _l("Internal")),
        ],
        default="external",
    )
    user_path = StringField(
        _l("User Path"),
        filters=[strip_filter],
        default="users/wizarr",
        validators=[
            DataRequired(),
            Regexp(r"^[\w\-./]+$", message=_l("Use letters, numbers, - _ . and /.")),
        ],
    )
    group_pks = SelectMultipleField(_l("Groups"), choices=[], validate_choice=False)

    jellyfin_ldap_login = BooleanField(
        _l("Switch Jellyfin accounts to LDAP login"), default=True
    )
    jellyfin_auth_provider = StringField(
        _l("Jellyfin Authentication Provider"),
        filters=[strip_filter],
        default=DEFAULT_JELLYFIN_LDAP_PROVIDER,
        validators=[DataRequired()],
    )


class LinkedInvitesForm(FlaskForm):
    """Bulk invites for the existing accounts of one Jellyfin server."""

    server_id = SelectField(_l("Jellyfin Server"), coerce=int, choices=[])
    expires = SelectField(
        _l("Invites expire after"),
        choices=[
            ("week", _l("1 week")),
            ("month", _l("1 month")),
            ("never", _l("Never")),
        ],
        default="month",
    )


class PlexMemberInvitesForm(FlaskForm):
    """Bulk invites for Plex members (Jellyfin, optionally Audiobookshelf)."""

    jellyfin_server_id = SelectField(_l("Jellyfin Server"), coerce=int, choices=[])
    expires = SelectField(
        _l("Invites expire after"),
        choices=[
            ("week", _l("1 week")),
            ("month", _l("1 month")),
            ("never", _l("Never")),
        ],
        default="month",
    )
    # "" is Wizarr's automatic choice; the other choices are filled per request
    wizard_bundle_id = SelectField(
        _l("Wizard bundle"), choices=[("", _l("Automatic"))], default=""
    )
    # "" means Jellyfin only; the servers are filled per request
    audiobookshelf_server_id = SelectField(
        _l("Also invite to Audiobookshelf"),
        choices=[("", _l("No, Jellyfin only"))],
        default="",
    )
