import datetime
import logging
import secrets
import string
from typing import Any

from sqlalchemy import and_, func, or_  # type: ignore

from app.extensions import db
from app.models import (
    Invitation,
    Library,
    MediaServer,
    User,
    invitation_servers,
    invitation_users,
)
from app.services.plex_restrictions import PlexRestrictions

MIN_CODESIZE = 6  # Minimum allowed invite code length
MAX_CODESIZE = 10  # Maximum allowed invite code length (default for generated codes)
CODESET = string.ascii_uppercase + string.digits

# Backwards-compat alias for existing usages
CODESIZE = MAX_CODESIZE


def _generate_code() -> str:
    """Generate a random invite code using the full *maximum* length (10 characters)."""
    return "".join(secrets.choice(CODESET) for _ in range(MAX_CODESIZE))


def is_invite_valid(code: str) -> tuple[bool, str]:
    # Quick length sanity check before hitting DB
    if not (MIN_CODESIZE <= len(code) <= MAX_CODESIZE):
        return False, "Invalid code length"

    # Try to load the Invitation by code (case-insensitive)
    invitation = Invitation.query.filter(
        db.func.lower(Invitation.code) == code.lower()  # case insensitive
    ).first()
    if not invitation:
        return False, "Invalid code"
    now = datetime.datetime.now(datetime.UTC)
    # Make database datetime timezone-aware (assumes UTC) for comparison
    if invitation.expires:
        expires_aware = invitation.expires.replace(tzinfo=datetime.UTC)
        if expires_aware <= now:
            return False, "Invitation has expired."
    if invitation.used is True and invitation.unlimited is not True:
        return False, "Invitation has already been used."
    return True, "okay"


def _get_form_list(form: Any, key: str) -> list[str]:
    """Get list from form, handling both WTForms and dict."""
    if hasattr(form, "getlist"):
        # WTForms object
        return form.getlist(key) or []
    # Regular dict
    value = form.get(key, [])
    if isinstance(value, list):
        return value
    if value:
        return [str(value)]
    return []


def _linked_member(raw_id: Any, servers: list[MediaServer]) -> User | None:
    """Check the "existing member" choice of a new invite.

    The member is one of:

    * an existing Jellyfin account on a selected Jellyfin server, which the
      invite hands over (renames);
    * a Plex member, whose Plex username the new accounts get;
    * any account of someone with an Authentik login, whose login the new
      accounts share.

    A member with an Authentik login always keeps it: the new accounts get
    the login's username (see app/services/authentik/logins.py). That name
    must be free on every selected server, the invite cannot include Plex
    (the person has Plex already), and only one open invite may name a
    member.
    """
    if not raw_id or not str(raw_id).isdigit():
        return None
    linked = db.session.get(User, int(raw_id))
    if linked is None or linked.server is None:
        raise ValueError("The selected account no longer exists.")
    if any(s.server_type == "plex" for s in servers):
        raise ValueError("An invite for an existing member cannot include Plex.")

    from app.services.authentik.linking import open_invite_clause
    from app.services.authentik.logins import login_of

    login = login_of(linked)
    is_plex = linked.server.server_type == "plex"
    # An account that already has a login is not handed over again
    handover = (
        linked.server.server_type == "jellyfin"
        and linked.server_id in {s.id for s in servers}
        and not linked.authentik_user_pk
    )
    if not (is_plex or handover or login):
        raise ValueError(
            "The existing Jellyfin account must be on a Jellyfin server "
            "selected for this invite."
        )

    # The name the new accounts get; a handover without a login lets the
    # member choose it.
    name = login.username if login else (linked.username if is_plex else None)
    if name:
        for server in servers:
            if handover and server.id == linked.server_id:
                continue  # the handed-over account itself
            taken = User.query.filter(
                User.server_id == server.id,
                func.lower(User.username) == name.lower(),
            ).first()
            if taken is None:
                continue
            if login and taken.authentik_user_pk == login.pk:
                raise ValueError(f"{name} already has an account on {server.name}.")
            if is_plex and not login and server.server_type == "jellyfin":
                raise ValueError(
                    f"Jellyfin already has an account named {name}. "
                    "Choose it as the existing Jellyfin account instead."
                )
            raise ValueError(f"{server.name} already has an account named {name}.")

    if Invitation.query.filter(
        Invitation.link_user_id == linked.id, open_invite_clause()
    ).first():
        raise ValueError("An unused invite for this member exists already.")
    return linked


def create_invite(form: Any) -> Invitation:
    """Takes a WTForms or dict-like `form` with the same keys as your old version."""
    # generate or validate provided code
    code = (form.get("code") or _generate_code()).strip().upper()

    if (
        not (MIN_CODESIZE <= len(code) <= MAX_CODESIZE)
        or Invitation.query.filter_by(code=code).first()
    ):
        raise ValueError("Invalid or duplicate code")

    now = datetime.datetime.now(datetime.UTC)
    expires_lookup = {
        "day": now + datetime.timedelta(days=1),
        "week": now + datetime.timedelta(days=7),
        "month": now + datetime.timedelta(days=30),
        "never": None,
    }

    # ── servers ────────────────────────────────────────────────────────────
    # Get selected server IDs from checkboxes
    server_ids = _get_form_list(form, "server_ids")

    if not server_ids:
        # No servers selected - this is now an error condition
        raise ValueError("At least one server must be selected")

    servers = MediaServer.query.filter(MediaServer.id.in_(server_ids)).all()

    # Sort servers to ensure Plex servers come first for mixed invitations
    plex_servers = [s for s in servers if s.server_type == "plex"]
    other_servers = [s for s in servers if s.server_type != "plex"]
    servers = plex_servers + other_servers

    # Validate the library selection before creating anything. The invite picker
    # (server_library_picker.html) emits a hidden `library_picker_used` marker; if
    # it is present but no box is checked, the admin opened the picker and cleared
    # it. That is almost always a mistake rather than a request for an invite that
    # grants nothing (which the media backends cannot represent anyway), so reject
    # it and point them at the permissive default. When the picker was never opened
    # there is no marker and the redeem-time fallback still grants all enabled
    # libraries, so unattended invites are unaffected.
    #
    # The submitted IDs are validated by resolving them against Library rows that
    # actually belong to one of the selected servers, not by their raw presence:
    # a stale or nonexistent ID would otherwise pass this check while resolving
    # to zero libraries below, committing an unscoped invite that the picker
    # appeared to have restricted.
    selected_library_ids = [
        int(lid) for lid in _get_form_list(form, "libraries") if str(lid).isdigit()
    ]
    resolved_libraries = (
        Library.query.filter(
            Library.id.in_(selected_library_ids),
            Library.server_id.in_([s.id for s in servers]),
        ).all()
        if selected_library_ids
        else []
    )
    if form.get("library_picker_used") and not resolved_libraries:
        raise ValueError(
            "Select at least one library, or leave the library selector "
            "untouched to grant access to all enabled libraries."
        )

    # An information-only invite makes no accounts, so it names no member
    link_user = (
        None
        if form.get("info_only")
        else _linked_member(form.get("link_user_id"), servers)
    )

    # Only a Plex share can carry these filters.
    restrictions = (
        PlexRestrictions.from_form(form) if plex_servers else PlexRestrictions()
    )

    invite = Invitation(
        code=code,
        used=False,
        used_at=None,
        created=now,
        expires=expires_lookup.get(form.get("expires")),
        unlimited=bool(form.get("unlimited")),
        duration=form.get("duration") or None,
        plex_allow_sync=bool(form.get("allowsync") or form.get("allow_downloads")),
        plex_home=bool(form.get("plex_home")),
        plex_allow_channels=bool(
            form.get("plex_allow_channels") or form.get("allow_live_tv")
        ),
        wizard_bundle_id=(
            int(form.get("wizard_bundle_id")) if form.get("wizard_bundle_id") else None
        ),
        # Universal flags for all servers
        allow_downloads=bool(
            form.get("allow_downloads")
            or form.get("allowsync")
            or form.get("audiobookshelf_allow_downloads")
        ),
        allow_live_tv=bool(
            form.get("allow_live_tv") or form.get("plex_allow_channels")
        ),
        allow_mobile_uploads=bool(form.get("allow_mobile_uploads")),
        # Jellyfin-specific options
        max_active_sessions=(
            int(form.get("max_active_sessions").strip())
            if form.get("max_active_sessions")
            and str(form.get("max_active_sessions")).strip().isdigit()
            else None
        ),
        **restrictions.invitation_columns(),
    )
    db.session.add(invite)
    db.session.flush()  # so invite.id exists, but not yet committed

    # Attach the selected servers via the new association table
    if servers:
        # Clear any existing server associations for this invite to avoid UNIQUE constraint violations
        # This handles cases where there might be leftover data from previous attempts
        db.session.execute(
            invitation_servers.delete().where(
                invitation_servers.c.invite_id == invite.id
            )
        )
        db.session.flush()  # Ensure the delete is committed before adding new records

        invite.servers.extend(servers)

    # Wire up library associations (resolved_libraries computed and validated above)
    if resolved_libraries:
        # Clear any existing library associations for this invite to avoid UNIQUE constraint violations
        # This handles cases where there might be leftover data from previous attempts
        from app.models import invite_libraries

        db.session.execute(
            invite_libraries.delete().where(invite_libraries.c.invite_id == invite.id)
        )
        db.session.flush()  # Ensure the delete is committed before adding new records

        # Since we're now using unique library IDs from the frontend,
        # we shouldn't have duplicates, but we'll keep the deduplication
        # logic as a safety measure
        seen_lib_ids = set()
        for lib in resolved_libraries:
            if lib.id not in seen_lib_ids:
                seen_lib_ids.add(lib.id)
                invite.libraries.append(lib)

    # Wire up LDAP user creation flag
    invite.create_ldap_user = bool(form.get("create_ldap_user"))

    # Authentik: create the login, and optionally hand over an existing
    # Jellyfin account (one person, so the invite becomes single-use)
    invite.create_authentik_user = bool(form.get("create_authentik_user"))
    if link_user is not None:
        invite.link_user_id = link_user.id
        invite.unlimited = False

    # Information only: the link shows the wizard steps and makes no accounts,
    # so the account options do not apply
    invite.info_only = bool(form.get("info_only"))
    if invite.info_only:
        invite.create_authentik_user = False
        invite.create_ldap_user = False
        invite.link_user_id = None

    db.session.commit()
    return invite


# ─── Multi-server helpers ───────────────────────────────────────────────────


def find_joined_user(
    code: str, server_id: int, *, username: str = "", email: str = ""
) -> User | None:
    """The user an invitee just created on this server through this invite.

    Matched on the code and server, then on whichever of username or email the
    invitee gave: an unlimited invite has one row per person, and an email-only
    join has no username. Newest first. Logs when nothing matches.
    """
    query = User.query.filter_by(code=code, server_id=server_id)
    given = []
    if username:
        given.append(User.username == username)
    if email:
        given.append(User.email == email)
    if given:
        query = query.filter(or_(*given))
    user = query.order_by(User.id.desc()).first()
    if user is None:
        logging.error(
            "User lookup failed for code=%s, server_id=%s. Server has %d users, "
            "code has %d users globally.",
            code,
            server_id,
            User.query.filter_by(server_id=server_id).count(),
            User.query.filter_by(code=code).count(),
        )
    return user


def mark_server_used(
    inv: Invitation, server_id: int, user: "User | None" = None
) -> None:
    """Mark the invitation as used for a specific server.

    When all attached servers are used we also flip the legacy `inv.used` flag
    so older paths continue to see the invite as consumed.

    This function automatically infers the user association from the invitation's
    used_by field or by finding a user with matching invitation code and server.

    After marking as used, it syncs users from the media server to ensure the
    newly created user appears in the users list.
    """
    db.session.execute(
        invitation_servers.update()
        .where(
            and_(
                invitation_servers.c.invite_id == inv.id,
                invitation_servers.c.server_id == server_id,
            )
        )
        .values(used=True, used_at=datetime.datetime.now(datetime.UTC))
    )

    # Check if *all* servers are now used (only for limited invitations)
    row = db.session.execute(
        invitation_servers.select().where(invitation_servers.c.invite_id == inv.id)
    ).all()
    if row and all(r.used for r in row) and not inv.unlimited:  # type: ignore
        # For limited invitations, mark as fully used when all servers are used
        # For unlimited invitations, this should already be True from the first usage
        inv.used = True
        inv.used_at = datetime.datetime.now(datetime.UTC)

    # Find or use the provided user who used this invitation on this server
    from app.models import User

    if not user:
        # No user provided, try to find by invitation code and server
        # Debug: List all users for this server and invitation code
        all_users = User.query.filter_by(server_id=server_id).all()
        users_with_code = User.query.filter_by(code=inv.code).all()
        logging.info(
            f"Debug: Server {server_id} has {len(all_users)} total users, "
            f"{len(users_with_code)} users with code '{inv.code}'"
        )
        for u in users_with_code:
            logging.info(
                f"  User with code '{inv.code}': {u.username} (server_id={u.server_id})"
            )

        user = User.query.filter_by(code=inv.code, server_id=server_id).first()
    else:
        logging.info(
            f"Using provided user {user.username} for invitation {inv.code} on server {server_id}"
        )

    if user:
        # Add this user to the invitation's users if not already present
        # This handles the many-to-many relationship properly
        existing_usage = db.session.execute(
            invitation_users.select().where(
                and_(
                    invitation_users.c.invite_id == inv.id,
                    invitation_users.c.user_id == user.id,
                )
            )
        ).first()

        if not existing_usage:
            # Record this user's usage of the invitation
            db.session.execute(
                invitation_users.insert().values(
                    invite_id=inv.id,
                    user_id=user.id,
                    used_at=datetime.datetime.now(datetime.UTC),
                    server_id=server_id,
                )
            )
            logging.info(
                f"Successfully recorded usage of invitation {inv.code} by user {user.username} on server {server_id}"
            )

        # Maintain backward compatibility: set used_by_id to the first user if not set
        if not inv.used_by_id:
            inv.used_by_id = user.id
            inv.used_by = user
    else:
        # User not found even after syncing - this is an issue
        logging.error(
            f"User not found for invitation {inv.code} on server {server_id} even after syncing. "
            f"Available users on this server: {[u.username + f'(code={u.code})' for u in all_users]}. "
            f"The invitation-user relationship cannot be created."
        )

    # For unlimited invitations, mark as used after first usage
    # This allows the invitation to show up correctly in the admin interface
    if inv.unlimited and not inv.used:
        inv.used = True
        inv.used_at = datetime.datetime.now(datetime.UTC)

    db.session.commit()


# ─── One redemption at a time for limited invitations ──────────────────────

# A claim from claim_invitation() blocks other redemptions for this long. A
# request that stops before release_invitation() leaves its claim; after this
# time, a new redemption can take it. Gunicorn stops a request after 120 s.
INVITATION_CLAIM_TIMEOUT = datetime.timedelta(minutes=10)


def _utc_now_naive() -> datetime.datetime:
    # The DateTime columns have no time zone. Naive UTC values compare the
    # same way on SQLite and on PostgreSQL, whatever the session time zone.
    return datetime.datetime.now(datetime.UTC).replace(tzinfo=None)


def claim_invitation(
    inv: Invitation, server_ids: list[int]
) -> datetime.datetime | None:
    """Reserve a limited invitation for one redemption, before any account exists.

    Only one caller at a time gets a claim for a server. That caller makes
    the accounts, records each server that succeeds with mark_server_used(),
    and then calls release_invitation() with the returned claim time, also
    after a failure. A caller that gets None must not make accounts.

    A conditional UPDATE sets ``used_at`` on the free invitation_server rows
    of ``server_ids`` and leaves ``used`` false. The claim succeeds only if it
    got all the unused rows. Because ``used`` does not change,
    is_invite_valid() in the join() of the media clients still accepts the
    code for the caller that won.

    Unlimited invitations are never claimed: many people can redeem them at
    the same time. Both functions commit or roll back the session, so call
    them when the session has no pending changes.
    """
    now = _utc_now_naive()
    if inv.unlimited or not server_ids:
        return now

    from sqlalchemy.exc import IntegrityError

    invite_id = inv.id
    pairs = invitation_servers.c
    of_servers = and_(pairs.invite_id == invite_id, pairs.server_id.in_(server_ids))

    claimed = db.session.execute(
        invitation_servers.update()
        .where(
            of_servers,
            pairs.used.is_(False),
            or_(
                pairs.used_at.is_(None),
                pairs.used_at < now - INVITATION_CLAIM_TIMEOUT,
            ),
        )
        .values(used_at=now)
    ).rowcount
    unused = db.session.execute(
        db.select(db.func.count())
        .select_from(invitation_servers)
        .where(of_servers, pairs.used.is_(False))
    ).scalar_one()
    if claimed and claimed == unused:
        db.session.commit()
        return now

    db.session.rollback()
    if claimed or unused:
        # Another redemption holds the claim for some of these servers.
        return None
    if db.session.execute(db.select(pairs.invite_id).where(of_servers)).first():
        # The invitation is used on all of these servers.
        return None

    # An old invitation without invitation_server rows. Add them as claimed:
    # the primary key lets only one redemption add them, and
    # mark_server_used() can then record the use.
    try:
        db.session.execute(
            invitation_servers.insert(),
            [
                {
                    "invite_id": invite_id,
                    "server_id": sid,
                    "used": False,
                    "used_at": now,
                }
                for sid in server_ids
            ],
        )
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return None
    return now


def release_invitation(
    inv: Invitation, server_ids: list[int], claimed_at: datetime.datetime | None
) -> None:
    """End a claim from claim_invitation() for the same servers.

    ``claimed_at`` is the value that claim_invitation() returned. Only the
    rows that still hold that claim become free: after INVITATION_CLAIM_TIMEOUT
    another redemption can take the claim, and this release must not end it.
    Servers that mark_server_used() recorded stay used. The other servers
    become free again, so the invitee can try again after a failure. This
    function does not raise: if the release fails, the claim expires after
    INVITATION_CLAIM_TIMEOUT.
    """
    from sqlalchemy.exc import SQLAlchemyError

    invite_id = None
    try:
        if not db.session.is_active:
            # A failed statement during provisioning left the transaction open.
            db.session.rollback()
        invite_id = inv.id
        if inv.unlimited or not server_ids or claimed_at is None:
            return

        pairs = invitation_servers.c
        db.session.execute(
            invitation_servers.update()
            .where(
                pairs.invite_id == invite_id,
                pairs.server_id.in_(server_ids),
                pairs.used.is_(False),
                pairs.used_at == claimed_at,
            )
            .values(used_at=None)
        )
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        logging.exception("Could not release the claim on invitation %s", invite_id)


def unused_servers(inv: Invitation, servers: list) -> list:
    """The servers of a limited invitation that no redemption has used yet.

    An unlimited invitation keeps all its servers. Call this after
    claim_invitation(), so that no other redemption changes the rows.
    """
    if inv.unlimited:
        return list(servers)
    used = set(
        db.session.execute(
            db.select(invitation_servers.c.server_id).where(
                invitation_servers.c.invite_id == inv.id,
                invitation_servers.c.used.is_(True),
            )
        ).scalars()
    )
    return [server for server in servers if server and server.id not in used]
