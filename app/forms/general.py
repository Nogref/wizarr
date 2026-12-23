from flask_babel import lazy_gettext as _l
from flask_wtf import FlaskForm
from wtforms import BooleanField, SelectField, StringField
from wtforms.validators import DataRequired, Length, Optional, ValidationError

from app.utils.urls import http_url


class GeneralSettingsForm(FlaskForm):
    server_name = StringField("Display Name", validators=[DataRequired()])
    wizard_acl_enabled = BooleanField(
        "Protect Wizard Access", default=True, validators=[Optional()]
    )
    expiry_action = SelectField(
        "Expiry Action",
        choices=[
            ("delete", "Delete User"),
            ("disable", "Disable User (if supported)"),
        ],
        default="delete",
        validators=[DataRequired()],
    )
    cinema_posters_source = SelectField(
        "Join Page Posters",
        choices=[],
        default="",
        validators=[Optional()],
    )

    # The app that the done page of the wizard offers for Jellyfin (fork)
    jellyfin_app_name = StringField(
        "Jellyfin App Name", validators=[Optional(), Length(max=40)]
    )
    jellyfin_app_url = StringField(
        "Jellyfin App Page",
        filters=[lambda value: value.strip() if value else value],
        validators=[Optional()],
    )

    def validate_jellyfin_app_url(self, field):
        if not http_url(field.data):
            raise ValidationError(
                _l("Enter an address that starts with http:// or https://.")
            )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from app.models import MediaServer

        self.cinema_posters_source.choices = [
            ("", "First server (default)"),
            ("invite", "The server the invite is for"),
        ] + [
            (str(server.id), server.name)
            for server in MediaServer.query.order_by(MediaServer.name).all()
        ]
