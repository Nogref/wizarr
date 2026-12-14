"""Turn an Authentik login off when the last Wizarr account that uses it goes.

Wizarr deletes User rows in several places: ``delete_user()``, removing a
user from one server, and the user sync of every media client. The sync
deletes the row of an account that an admin removed on the media server
itself, so it never goes through ``delete_user()``. Without this module the
Authentik login of such an account stayed active, and Wizarr lost its pk.

Session events catch every ORM delete of a User row:

* ``before_flush`` notes the Authentik pk of each User that is deleted;
* ``after_flush_postexec`` keeps the pks that no remaining enabled row uses,
  and reads the Authentik settings while the transaction can still run SQL;
* ``after_commit`` turns those Authentik users off. The network calls come
  after the commit, so the SQLite write lock is not held while Authentik
  answers, and a rolled-back delete never turns a login off;
* ``after_rollback`` forgets the pks.

Rows that the database deletes by itself (``ON DELETE CASCADE`` when a whole
media server is removed) are not seen here.
"""

from __future__ import annotations

import logging

from sqlalchemy import event, select

from app.extensions import db
from app.models import AuthentikConfiguration, User

logger = logging.getLogger(__name__)

_DELETED = "authentik_deleted_pks"
_TURN_OFF = "authentik_turn_off"
_registered = False


def _note_deleted_users(session, _flush_context, _instances) -> None:
    pks = {
        obj.authentik_user_pk
        for obj in session.deleted
        if isinstance(obj, User) and obj.authentik_user_pk
    }
    if pks:
        session.info.setdefault(_DELETED, set()).update(pks)


def _keep_orphaned_pks(session, _flush_context) -> None:
    pks = session.info.pop(_DELETED, None)
    if not pks:
        return
    from app.services.ldap.encryption import decrypt_credential

    with session.no_autoflush:
        config = session.execute(
            select(AuthentikConfiguration).limit(1)
        ).scalar_one_or_none()
        if config is None or not config.enabled:
            return
        still_used = set(
            session.execute(
                select(User.authentik_user_pk).where(
                    User.authentik_user_pk.in_(pks), User.is_disabled.is_(False)
                )
            ).scalars()
        )
        orphans = pks - still_used
        if not orphans:
            return
        # after_commit cannot run SQL, so keep plain values for it
        pending = session.info.setdefault(_TURN_OFF, {"pks": set()})
        pending.update(
            url=config.url,
            token=decrypt_credential(config.api_token_encrypted or ""),
            verify=config.verify_cert,
        )
        pending["pks"].update(orphans)


def _turn_off_after_commit(session) -> None:
    pending = session.info.pop(_TURN_OFF, None)
    if not pending or not pending["pks"]:
        return
    from .client import AuthentikClient, AuthentikError

    client = AuthentikClient(
        pending["url"], pending["token"], verify_cert=pending["verify"]
    )
    for pk in sorted(pending["pks"]):
        try:
            client.set_active(pk, False)
            logger.info("Turned Authentik user %s off: its last account is gone", pk)
        except AuthentikError:
            logger.exception("Could not turn Authentik user %s off", pk)


def _forget(session) -> None:
    session.info.pop(_DELETED, None)
    session.info.pop(_TURN_OFF, None)


def register() -> None:
    """Listen on Wizarr's session. Safe to call more than once."""
    global _registered
    if _registered:
        return
    event.listen(db.session, "before_flush", _note_deleted_users)
    event.listen(db.session, "after_flush_postexec", _keep_orphaned_pks)
    event.listen(db.session, "after_commit", _turn_off_after_commit)
    event.listen(db.session, "after_rollback", _forget)
    _registered = True
