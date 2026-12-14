"""
Simple workflow implementations for invitation flows.
"""

import logging
import secrets
from abc import ABC, abstractmethod
from typing import Any

from flask import session, url_for
from flask_babel import gettext as _

from app.models import Invitation, MediaServer
from app.services.media.service import get_client_for_media_server
from app.services.ombi_client import invite_user_to_connections

from .results import InvitationResult, ProcessingStatus, ServerResult
from .strategies import StrategyFactory


def _get_server_colors(server_type: str | None) -> dict[str, str]:
    """Get color scheme for a specific server type.

    Args:
        server_type: Server type string (e.g., 'plex', 'jellyfin', 'emby', 'audiobookshelf')

    Returns:
        Dictionary containing:
        - gradient_start: Starting color for gradient
        - gradient_end: Ending color for gradient
        - shadow_color: RGBA color for box shadow (with 0.3 alpha)

    Note:
        Default colors (Plex red) are used for unknown server types and as fallback.
    """
    color_schemes = {
        "plex": {
            "gradient_start": "#fe4155",
            "gradient_end": "#fe4155",
            "shadow_color": "rgba(254, 65, 85, 0.3)",
        },
        "jellyfin": {
            "gradient_start": "#AA5CC3",
            "gradient_end": "#00A4DC",
            "shadow_color": "rgba(0, 164, 220, 0.3)",
        },
        "audiobookshelf": {
            "gradient_start": "#DDBC82",
            "gradient_end": "#8D6229",
            "shadow_color": "rgba(141, 98, 41, 0.3)",
        },
        "emby": {
            "gradient_start": "#52b64b",
            "gradient_end": "#52b64b",
            "shadow_color": "rgba(82, 182, 75, 0.3)",
        },
    }

    # Return server-specific colors or default to Plex colors
    return color_schemes.get(  # type: ignore
        server_type,
        color_schemes["plex"],
    )


def _create_join_form_template_data(
    invitation: Invitation,
    servers: list[MediaServer],
    *,
    form=None,
    error: str | None = None,
) -> dict[str, Any]:
    """Build the complete template context for form-based invite screens."""
    from app.forms.join import JoinForm
    from app.services.authentik.logins import signup_plan
    from app.services.server_name_resolver import resolve_invitation_server_name

    if form is None:
        form = JoinForm()
    form.code.data = invitation.code
    # A member keeps the name of their Authentik login, or their Plex name
    plan = signup_plan(invitation)
    locked = plan.username
    if locked:
        form.username.data = locked

    primary_server = servers[0] if servers else None
    server_type = primary_server.server_type if primary_server else "jellyfin"
    server_name = resolve_invitation_server_name(servers)
    colors = _get_server_colors(server_type)

    context = {
        "template_name": "welcome-jellyfin.html",
        "form": form,
        "server_type": server_type,
        "server_name": server_name,
        "servers": servers,
        "gradient_start": colors["gradient_start"],
        "gradient_end": colors["gradient_end"],
        "shadow_color": colors["shadow_color"],
        "show_form": bool(error) or bool(getattr(form, "errors", None)),
        "locked_username": locked,
        "existing_login": plan.login.username if plan.login else None,
        "hide_credentials": plan.hides_credentials,
    }
    if error:
        context["error"] = error
    return context


class InvitationWorkflow(ABC):
    """Base class for invitation workflows."""

    def __init__(self):
        self.logger = logging.getLogger(self.__class__.__name__)

    @abstractmethod
    def show_initial_form(
        self, invitation: Invitation, servers: list[MediaServer]
    ) -> InvitationResult:
        """Show the initial form for this workflow type."""

    @abstractmethod
    def process_submission(
        self,
        invitation: Invitation,
        servers: list[MediaServer],
        form_data: dict[str, Any],
    ) -> InvitationResult:
        """Process form submission for this workflow type."""

    def _process_servers(
        self,
        servers: list[MediaServer],
        form_data: dict[str, Any],
        invitation_code: str,
    ) -> tuple[list[ServerResult], list[ServerResult]]:
        """Process account creation for multiple servers."""
        successful = []
        failed = []

        for server in servers:
            try:
                client = get_client_for_media_server(server)
                ok, msg = client.join(
                    username=form_data.get("username", ""),
                    password=form_data.get("password", ""),
                    confirm=form_data.get("confirm_password", ""),
                    email=form_data.get("email", ""),
                    code=invitation_code,
                )

                result = ServerResult(
                    server=server, success=ok, message=msg, user_created=ok
                )

                if ok:
                    successful.append(result)

                    # Mark invitation as used for this server
                    from app.models import Invitation
                    from app.services.invites import find_joined_user, mark_server_used

                    invitation = Invitation.query.filter_by(
                        code=invitation_code
                    ).first()
                    if invitation:
                        # Find the user that was created for this server
                        # Flush and commit to ensure we can see the newly created user
                        from app.extensions import db

                        db.session.flush()
                        db.session.commit()

                        user = find_joined_user(
                            invitation_code,
                            server.id,
                            username=form_data.get("username", ""),
                            email=form_data.get("email", ""),
                        )
                        # Only set used_by for unlimited invites if not already set
                        # For limited invites, used_by should track the single user
                        if user and (
                            not invitation.unlimited or not invitation.used_by
                        ):
                            invitation.used_by = user  # type: ignore
                        mark_server_used(invitation, server.id, user)

                    # Invite user to connected external services (Ombi/Overseerr)
                    try:
                        connection_results = invite_user_to_connections(
                            username=form_data.get("username", ""),
                            email=form_data.get("email", ""),
                            server_id=server.id,
                            password=form_data.get("password", ""),
                        )

                        # Log connection results for debugging
                        for conn_result in connection_results:
                            if conn_result["status"] == "success":
                                self.logger.info(
                                    "User %r invited to %s",
                                    form_data.get("username"),
                                    conn_result["connection_name"],
                                )
                            elif conn_result["status"] == "error":
                                self.logger.warning(
                                    f"Failed to invite user to {conn_result['connection_name']}: {conn_result['message']}"
                                )
                    except Exception as e:
                        self.logger.error(
                            f"Error inviting user to connections for server {server.name}: {e}"
                        )
                else:
                    failed.append(result)

            except Exception as e:
                self.logger.error(f"Failed to process server {server.name}: {e}")
                failed.append(
                    ServerResult(
                        server=server,
                        success=False,
                        message=f"Error: {e!s}",
                        user_created=False,
                    )
                )

        return successful, failed

    def _validate_join_form(
        self, form_data: dict[str, Any], *, locked_username: str | None = None
    ) -> tuple[bool, dict[str, Any], Any]:
        """Validate submitted account data using the public join form rules.

        With ``locked_username`` (the member's login or Plex username) the
        submitted username is replaced, and the length and character rules
        are skipped: the name is not the invitee's choice.
        """
        from werkzeug.datastructures import MultiDict
        from wtforms.validators import DataRequired

        from app.forms.join import JoinForm

        if locked_username:
            form_data = {**form_data, "username": locked_username}
        form = JoinForm(formdata=MultiDict(form_data))
        if locked_username:
            form.username.validators = [DataRequired()]
        if not form.validate():
            return False, form_data, form

        validated_data = dict(form_data)
        validated_data.update(
            {
                "username": form.username.data or "",
                "email": form.email.data or "",
                "password": form.password.data or "",
                "confirm_password": form.confirm_password.data or "",
                "code": form.code.data or "",
            }
        )
        return True, validated_data, form

    def _create_success_result(
        self,
        invitation: Invitation,
        successful: list[ServerResult],
        failed: list[ServerResult],
    ) -> InvitationResult:
        """Create success result with wizard redirect."""
        invitation_code = invitation.code
        session["wizard_access"] = invitation_code
        bundle_id = getattr(invitation, "wizard_bundle_id", None)
        if bundle_id:
            session["wizard_bundle_id"] = bundle_id
        else:
            session.pop("wizard_bundle_id", None)

        if not failed:
            status = ProcessingStatus.SUCCESS
            message = "Accounts created successfully on all servers"
        else:
            status = ProcessingStatus.PARTIAL_SUCCESS
            message = f"Accounts created on {len(successful)} of {len(successful) + len(failed)} servers"

        redirect_url = "/wizard/"
        if bundle_id:
            redirect_url = url_for("wizard.bundle_view", idx=0)

        return InvitationResult(
            status=status,
            message=message,
            successful_servers=successful,
            failed_servers=failed,
            redirect_url=redirect_url,
            session_data={
                "wizard_access": invitation_code,
                "invitation_in_progress": True,
                "wizard_bundle_id": bundle_id,
            },
        )


class FormBasedWorkflow(InvitationWorkflow):
    """Workflow for form-based authentication servers."""

    def show_initial_form(
        self, invitation: Invitation, servers: list[MediaServer]
    ) -> InvitationResult:
        """Show form-based authentication form."""
        return InvitationResult(
            status=ProcessingStatus.AUTHENTICATION_REQUIRED,
            message="Authentication required",
            successful_servers=[],
            failed_servers=[],
            template_data=_create_join_form_template_data(invitation, servers),
            session_data={"invitation_in_progress": True},
        )

    def process_submission(
        self,
        invitation: Invitation,
        servers: list[MediaServer],
        form_data: dict[str, Any],
    ) -> InvitationResult:
        """Process form submission."""
        from app.services.authentik.linking import link_member_identity
        from app.services.authentik.logins import signup_plan
        from app.services.authentik.signup import InvitationAuthentikHandler

        authentik_handler = InvitationAuthentikHandler(invitation)
        plan = signup_plan(invitation)
        if plan.login is not None:
            # The member keeps their Authentik login: check it is still there
            state, details = authentik_handler.use_existing(plan.login.pk, servers)
            if state == "gone":
                self.logger.warning("Invitation %s: %s", invitation.code, details)
                plan = signup_plan(invitation)  # a new login, with a password
            elif state == "error":
                self.logger.error(
                    "Authentik login %s cannot be reused for invitation %s: %s",
                    plan.login.pk,
                    invitation.code,
                    details,
                )
                return self._create_auth_error_result(
                    invitation,
                    servers,
                    _(
                        "Your account could not be created. "
                        "Contact the server administrator."
                    ),
                )
        locked = plan.username
        if authentik_handler.reused_pk is not None and plan.login is not None:
            locked = authentik_handler.reused_user.get("username") or locked
            if plan.hides_credentials:
                # The member signs in with their Authentik password. The new
                # accounts get a random one that nobody uses.
                random_password = secrets.token_urlsafe(24) + "aA1"
                form_data = {
                    **form_data,
                    "email": authentik_handler.reused_user.get("email")
                    or plan.login.email,
                    "password": random_password,
                    "confirm_password": random_password,
                }
        form_valid, validated_data, form = self._validate_join_form(
            form_data, locked_username=locked
        )
        if not form_valid:
            return self._create_auth_error_result(
                invitation,
                servers,
                "Please correct the highlighted fields.",
                form=form,
            )
        form_data = validated_data

        # Authenticate
        strategy = StrategyFactory.create_strategy(servers)
        auth_success, auth_message, _user_data = strategy.authenticate(
            servers, form_data
        )

        if not auth_success:
            return self._create_auth_error_result(invitation, servers, auth_message)

        # Create LDAP user if configured
        from app.services.ldap.invitation_ldap import InvitationLDAPHandler

        ldap_handler = InvitationLDAPHandler(invitation)

        if ldap_handler.should_create_ldap_user():
            # An existing directory account stays as it is.
            if ldap_handler.user_exists(form_data.get("username", "")):
                form.username.errors.append(
                    _("This username is already taken. Choose another username.")
                )
                return self._create_auth_error_result(
                    invitation,
                    servers,
                    _("Please correct the highlighted fields."),
                    form=form,
                )

            ldap_success, ldap_result = ldap_handler.create_ldap_user(
                username=form_data.get("username", ""),
                email=form_data.get("email", ""),
                password=form_data.get("password", ""),
            )

            if not ldap_success:
                # The details can hold DNs and directory errors: log them for
                # the admin, and show the invitee a general message.
                self.logger.error(
                    "LDAP user creation failed for invitation %s: %s",
                    invitation.code,
                    ldap_result,
                )
                return self._create_auth_error_result(
                    invitation,
                    servers,
                    _(
                        "Your account could not be created. "
                        "Contact the server administrator."
                    ),
                )

        # Create the Authentik login if configured (and not reused)
        if (
            authentik_handler.reused_pk is None
            and authentik_handler.should_create_user()
        ):
            username = form_data.get("username", "")
            email = form_data.get("email", "")
            if not email:
                form.email.errors.append(_("An email address is required."))
            elif authentik_handler.username_taken(username):
                form.username.errors.append(
                    _(
                        "An account with your Plex username exists already. "
                        "Ask the server admin for help."
                    )
                    if locked
                    else _("This username is already taken. Choose another username.")
                )
            if form.email.errors or form.username.errors:
                ldap_handler.remove_created_user()
                return self._create_auth_error_result(
                    invitation,
                    servers,
                    _("Please correct the highlighted fields."),
                    form=form,
                )

            ak_success, ak_result = authentik_handler.create_user(
                username=username,
                email=email,
                password=form_data.get("password", ""),
            )
            if not ak_success:
                self.logger.error(
                    "Authentik user creation failed for invitation %s: %s",
                    invitation.code,
                    ak_result,
                )
                ldap_handler.remove_created_user()
                return self._create_auth_error_result(
                    invitation,
                    servers,
                    _(
                        "Your account could not be created. "
                        "Contact the server administrator."
                    ),
                )

        # Process servers
        successful, failed = self._process_servers(servers, form_data, invitation.code)

        # No media account was made: remove the directory user of this signup,
        # so that a retry can use the same username.
        if not successful:
            ldap_handler.remove_created_user()
            authentik_handler.remove_created_user()
        else:
            authentik_handler.finish(form_data.get("username", ""))
            link_member_identity(invitation, form_data.get("username", ""))

        # Mark newly created users as LDAP users if LDAP user was created
        if successful and ldap_handler.should_create_ldap_user():
            from app.extensions import db
            from app.models import User

            User.query.filter_by(code=invitation.code).update(
                {"is_ldap_user": True}, synchronize_session=False
            )
            db.session.commit()

        if successful:
            return self._create_success_result(invitation, successful, failed)
        return self._create_server_error_result(invitation, servers, failed)

    def _create_auth_error_result(
        self,
        invitation: Invitation,
        servers: list[MediaServer],
        error_message: str,
        form: Any | None = None,
    ) -> InvitationResult:
        """Create result for authentication errors."""
        return InvitationResult(
            status=ProcessingStatus.FAILURE,
            message=error_message,
            successful_servers=[],
            failed_servers=[],
            template_data=_create_join_form_template_data(
                invitation, servers, form=form, error=error_message
            ),
            session_data={"invitation_in_progress": True},
        )

    def _create_server_error_result(
        self,
        invitation: Invitation,
        servers: list[MediaServer],
        failed: list[ServerResult],
    ) -> InvitationResult:
        """Create result for server failures."""
        error_messages = [
            f"{result.server.name}: {result.message}" for result in failed
        ]
        error_text = "; ".join(error_messages)

        return InvitationResult(
            status=ProcessingStatus.FAILURE,
            message=error_text,
            successful_servers=[],
            failed_servers=failed,
            template_data=_create_join_form_template_data(
                invitation, servers, error=error_text
            ),
            session_data={"invitation_in_progress": True},
        )


class PlexOAuthWorkflow(InvitationWorkflow):
    """Workflow for Plex OAuth authentication."""

    def show_initial_form(
        self, invitation: Invitation, servers: list[MediaServer]
    ) -> InvitationResult:
        """Show Plex OAuth form."""
        from app.services.server_name_resolver import resolve_invitation_server_name

        # Resolve the server name to display
        server_name = resolve_invitation_server_name(servers)

        # Get server-specific color scheme for theming (always Plex for this workflow)
        colors = _get_server_colors("plex")

        return InvitationResult(
            status=ProcessingStatus.OAUTH_PENDING,
            message="Plex OAuth authentication required",
            successful_servers=[],
            failed_servers=[],
            template_data={
                "template_name": "user-plex-login.html",
                "code": invitation.code,
                "oauth_url": f"/oauth/plex?code={invitation.code}",
                "server_name": server_name,
                "gradient_start": colors["gradient_start"],
                "gradient_end": colors["gradient_end"],
                "shadow_color": colors["shadow_color"],
            },
            session_data={"invitation_in_progress": True},
        )

    def process_submission(
        self,
        invitation: Invitation,
        servers: list[MediaServer],
        form_data: dict[str, Any],
    ) -> InvitationResult:
        """Process OAuth submission."""
        # Check if we have OAuth token. The session does not keep it: nothing
        # has checked it with Plex here.
        oauth_token = form_data.get("oauth_token")

        if not oauth_token:
            return self.show_initial_form(invitation, servers)

        # Process servers
        successful, failed = self._process_servers(servers, form_data, invitation.code)

        if successful:
            return self._create_success_result(invitation, successful, failed)
        return self._create_oauth_error_result(
            invitation, "Failed to create Plex account"
        )

    def _create_oauth_error_result(
        self, invitation: Invitation, error_message: str
    ) -> InvitationResult:
        """Create result for OAuth errors."""
        from typing import Any, cast

        from app.services.server_name_resolver import resolve_invitation_server_name

        # Get servers from invitation and resolve the server name
        servers = []
        if hasattr(invitation, "servers") and invitation.servers:
            try:
                servers_iter = cast(Any, invitation.servers)
                servers = list(servers_iter)
            except (TypeError, AttributeError):
                servers = []
        server_name = resolve_invitation_server_name(servers)

        return InvitationResult(
            status=ProcessingStatus.FAILURE,
            message=error_message,
            successful_servers=[],
            failed_servers=[],
            template_data={
                "template_name": "user-plex-login.html",
                "code": invitation.code,
                "error": error_message,
                "server_name": server_name,
            },
            session_data={"invitation_in_progress": True},
        )


class MixedWorkflow(InvitationWorkflow):
    """Workflow for mixed Plex + other server authentication.

    The Plex sign-in (POST /join) shares the Plex servers and records the Plex
    user of this browser (app/services/plex_join.py). Then the password step
    (/j/<code>/password) makes the accounts on the other servers with the
    name of that Plex user. This workflow makes no account itself.
    """

    def show_initial_form(
        self, invitation: Invitation, servers: list[MediaServer]
    ) -> InvitationResult:
        """Show the Plex sign-in, or go to the password step after it."""
        from app.services import plex_join

        if plex_join.recorded_user(invitation) is not None:
            return InvitationResult(
                status=ProcessingStatus.REDIRECT_REQUIRED,
                message="Plex sign-in done",
                successful_servers=[],
                failed_servers=[],
                redirect_url=url_for("public.password_prompt", code=invitation.code),
            )

        from app.services.server_name_resolver import resolve_invitation_server_name

        # Resolve the server name to display
        server_name = resolve_invitation_server_name(servers)

        # Get server-specific color scheme for theming (Plex for mixed workflow)
        colors = _get_server_colors("plex")

        return InvitationResult(
            status=ProcessingStatus.OAUTH_PENDING,
            message="Plex OAuth authentication required",
            successful_servers=[],
            failed_servers=[],
            template_data={
                "template_name": "user-plex-login.html",
                "code": invitation.code,
                "oauth_url": f"/oauth/plex?code={invitation.code}",
                "server_name": server_name,
                "gradient_start": colors["gradient_start"],
                "gradient_end": colors["gradient_end"],
                "shadow_color": colors["shadow_color"],
            },
            session_data={"invitation_in_progress": True},
        )

    def process_submission(
        self,
        invitation: Invitation,
        servers: list[MediaServer],
        form_data: dict[str, Any],  # noqa: ARG002
    ) -> InvitationResult:
        """Make no account here: the Plex sign-in and the password step do."""
        return self.show_initial_form(invitation, servers)


class WorkflowFactory:
    """Factory for creating appropriate workflows."""

    @staticmethod
    def create_workflow(servers: list[MediaServer]) -> InvitationWorkflow:
        """Create appropriate workflow based on server types."""
        if not servers:
            return FormBasedWorkflow()

        server_types = {server.server_type for server in servers}

        # Check for mixed scenario
        has_plex = "plex" in server_types
        has_others = len(server_types) > 1 or not has_plex

        if has_plex and has_others:
            return MixedWorkflow()

        if has_plex:
            return PlexOAuthWorkflow()

        return FormBasedWorkflow()
