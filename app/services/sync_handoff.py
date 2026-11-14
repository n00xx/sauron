"""Hand a member from the storefront's "Sincronizar" page into Quick Connect.

Quick Connect authorises a TV against one Jellyfin account with the ADMIN API
key, so the account it targets must come from somewhere the request cannot
choose. For a buyer that is the session set when they redeem their invitation
(app/services/wizard_identity.py). A member connecting another device later has
no invitation to redeem, so the storefront proves their password instead and
mints one of these handoffs through the API; the browser spends it once at
``/sync/<token>`` and gets a short-lived sync session for that account.

The token is the only bearer credential in the flow, hence: 256 random bits,
only its hash stored, two minutes to live, spent by a conditional UPDATE so
two concurrent requests cannot both win.
"""

import datetime
import hashlib
import logging
import re
import secrets

from sqlalchemy import update

from app.extensions import db
from app.models import SyncHandoff, User
from app.services.expiry import get_expiry_status

logger = logging.getLogger("wizarr.sync_handoff")

# Long enough for the redirect the storefront performs right after minting,
# short enough that a token copied out of a log or a history entry is dead.
HANDOFF_TTL_SECONDS = 120

# How long a spent handoff keeps Quick Connect open in that browser. Covers
# installing Moonfin on a TV and connecting two or three devices in a row.
SYNC_SESSION_TTL_SECONDS = 30 * 60

# Spent or expired rows are kept a day for forensics, then pruned on the next mint.
_RETENTION = datetime.timedelta(days=1)

# Where a member with a dead link or session goes to start over.
SYNC_RETRY_URL = "https://neexy.net/sincronizar"

# secrets.token_urlsafe(32) is always 43 characters of this alphabet.
_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{43}$")


def _utcnow() -> datetime.datetime:
    """Naive UTC, the format every DateTime column in this database uses."""
    return datetime.datetime.now(datetime.UTC).replace(tzinfo=None)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def is_membership_active(user: User) -> bool:
    """Disabled or past its expiry means no new devices.

    Both checks are needed: the expiry sweep runs on an interval (and in
    restrict mode it never sets ``is_disabled``), so a membership can be past
    its date while the flag still reads False.
    """
    return not user.is_disabled and get_expiry_status(user.expires) != "expired"


def supports_quick_connect(user: User) -> bool:
    server = getattr(user, "server", None)
    return server is not None and server.server_type == "jellyfin"


def create_handoff(user: User) -> str:
    """Mint a single-use token for *user* and return it in the clear.

    The caller has already proved the member's password. This function does
    NOT re-check membership status; the API route does, before calling it.
    """
    now = _utcnow()
    db.session.execute(
        SyncHandoff.__table__.delete().where(SyncHandoff.expires_at < now - _RETENTION)
    )
    token = secrets.token_urlsafe(32)
    db.session.add(
        SyncHandoff(
            token_hash=_hash(token),
            user_id=user.id,
            created_at=now,
            expires_at=now + datetime.timedelta(seconds=HANDOFF_TTL_SECONDS),
        )
    )
    db.session.commit()
    logger.info("Sync handoff minted for user %s", user.id)
    return token


def consume_handoff(token: str) -> User | None:
    """Spend *token* and return its account, or None for any problem.

    None covers malformed, unknown, already spent, expired, account deleted,
    account no longer active and not a Jellyfin account. The caller shows one
    "link expired" page for all of them.
    """
    if not isinstance(token, str) or not _TOKEN_PATTERN.match(token):
        return None

    now = _utcnow()
    token_hash = _hash(token)
    result = db.session.execute(
        update(SyncHandoff)
        .where(
            SyncHandoff.token_hash == token_hash,
            SyncHandoff.used_at.is_(None),
            SyncHandoff.expires_at > now,
        )
        .values(used_at=now)
    )
    if result.rowcount != 1:
        db.session.rollback()
        logger.info("Sync handoff refused (unknown, spent or expired)")
        return None

    user_id = db.session.execute(
        db.select(SyncHandoff.user_id).where(SyncHandoff.token_hash == token_hash)
    ).scalar_one()
    db.session.commit()

    user = db.session.get(User, user_id)
    if (
        user is None
        or not supports_quick_connect(user)
        or not is_membership_active(user)
    ):
        logger.info("Sync handoff spent but account %s is not eligible", user_id)
        return None

    logger.info("Sync handoff spent for user %s", user_id)
    return user
