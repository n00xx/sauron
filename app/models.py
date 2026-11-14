import json
from datetime import UTC, datetime
from typing import Any

from flask_login import UserMixin

from .extensions import db
from .services.notification_events import default_subscription

invite_libraries = db.Table(
    "invite_library",
    db.Column(
        "invite_id",
        db.Integer,
        db.ForeignKey("invitation.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    db.Column(
        "library_id",
        db.Integer,
        db.ForeignKey("library.id", ondelete="CASCADE"),
        primary_key=True,
    ),
)

# ─────────────────────────────────────────────────────────────────────────────
# New association table to enable multi-server invitations  (2025-06)
invitation_servers = db.Table(
    "invitation_server",
    db.Column(
        "invite_id",
        db.Integer,
        db.ForeignKey("invitation.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    db.Column(
        "server_id",
        db.Integer,
        db.ForeignKey("media_server.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    # Track per-server usage so a single invite can be consumed independently
    db.Column("used", db.Boolean, default=False, nullable=False),
    db.Column("used_at", db.DateTime, nullable=True),
    # Track per-server expiry (overrides invitation.expires for this specific server)
    db.Column("expires", db.DateTime, nullable=True),
)

# ────────────────────────────────────────────────────────────────────────────
# New association table for tracking invitation usage by users (2025-08)
# ────────────────────────────────────────────────────────────────────────────
invitation_users = db.Table(
    "invitation_user",
    db.Column(
        "invite_id",
        db.Integer,
        db.ForeignKey("invitation.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    db.Column(
        "user_id",
        db.Integer,
        db.ForeignKey("user.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    # Track when this user used this invitation
    db.Column(
        "used_at", db.DateTime, default=lambda: datetime.now(UTC), nullable=False
    ),
    # Track which server the user was created on when using this invitation
    db.Column(
        "server_id",
        db.Integer,
        db.ForeignKey("media_server.id", ondelete="SET NULL"),
        nullable=True,
    ),
)


class Invitation(db.Model):
    __tablename__ = "invitation"
    # Ids are never reused: the storefront acts on them long after the fact
    # (refunds, renewal reverts). See migration 20260928_no_id_reuse.
    __table_args__ = {"sqlite_autoincrement": True}
    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String, nullable=False)
    used = db.Column(db.Boolean, default=False, nullable=False)
    used_at = db.Column(db.DateTime, nullable=True)
    created = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)

    # Provisional reservation held while an account is being provisioned. Kept
    # separate from `used` on purpose: `used` means "an account was actually
    # created", and every media-server client re-validates the code from inside
    # `_do_join`, so reusing `used` as the claim marker made an invitation
    # reject the very signup it had been claimed for. `claim_token` identifies
    # the holder so a stalled request cannot release someone else's claim.
    claimed_at = db.Column(db.DateTime, nullable=True)
    claim_token = db.Column(db.String, nullable=True)

    # DEPRECATED: Legacy single-user relationship for backward compatibility
    # Will be removed in a future version - use 'users' relationship instead
    used_by_id = db.Column(
        db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"), nullable=True
    )
    used_by = db.relationship("User", foreign_keys=[used_by_id])

    # NEW: Many-to-many relationship to track all users who used this invitation
    users = db.relationship(
        "User",
        secondary=invitation_users,
        backref=db.backref("used_invitations", lazy=True),
        lazy="select",
    )
    expires = db.Column(db.DateTime, nullable=True)
    unlimited = db.Column(db.Boolean, nullable=True)
    duration = db.Column(db.String, nullable=True)
    specific_libraries = db.Column(db.String, nullable=True)
    plex_allow_sync = db.Column(db.Boolean, default=False, nullable=True)
    plex_home = db.Column(db.Boolean, default=False, nullable=True)
    plex_allow_channels = db.Column(db.Boolean, default=False, nullable=True)
    server_id = db.Column(
        db.Integer, db.ForeignKey("media_server.id", ondelete="SET NULL"), nullable=True
    )
    server = db.relationship(
        "MediaServer",
        backref=db.backref("primary_invites", lazy=True, passive_deletes=True),
        passive_deletes=True,
    )

    libraries = db.relationship(
        "Library",
        secondary=invite_libraries,
        back_populates="invites",
    )

    # Link to one or many MediaServer rows (multi-server invites)
    servers = db.relationship(
        "MediaServer",
        secondary=invitation_servers,
        back_populates="invites",
    )

    # ── NEW: link invitation to an explicit wizard bundle ────────────
    wizard_bundle_id = db.Column(
        db.Integer, db.ForeignKey("wizard_bundle.id"), nullable=True
    )
    wizard_bundle = db.relationship(
        "WizardBundle", backref=db.backref("invitations", lazy=True)
    )

    # Universal invite toggles (work for all server types)
    allow_downloads = db.Column(db.Boolean, default=False, nullable=True)
    allow_live_tv = db.Column(db.Boolean, default=False, nullable=True)
    allow_mobile_uploads = db.Column(db.Boolean, default=False, nullable=True)

    # Jellyfin options
    max_active_sessions = db.Column(db.Integer, nullable=True)  # 0 = unlimited/infinity
    # Jellyfin transcoding playback toggles. The audio toggle's checkbox is
    # rendered checked by default in the invite modal (templates/modals/invite.html);
    # video is opt-in. The column default below only applies when the field is
    # omitted entirely (e.g. API-created invitations), not to the UI default.
    allow_transcode_audio = db.Column(db.Boolean, default=False, nullable=True)
    allow_transcode_video = db.Column(db.Boolean, default=False, nullable=True)

    # LDAP integration (2025-12)
    create_ldap_user = db.Column(db.Boolean, default=False, nullable=True)

    # The one email this invitation may create an account with. Set by the
    # storefront's free trial, which has already proven the visitor owns that
    # inbox: the join form shows it prefilled and read-only, and the server
    # uses it whatever the browser submits, so the trial cannot be redeemed
    # under a different (or throwaway) address. NULL = the person types their
    # own, as before.
    bound_email = db.Column(db.String, nullable=True)

    def __init__(self, **kwargs):
        super().__init__(**kwargs)

    # Helper methods for the new many-to-many relationship
    def get_all_users(self):
        """Get all users who have used this invitation."""
        return list(self.users)  # type: ignore

    def get_user_count(self):
        """Get the total number of users who have used this invitation."""
        return len(list(self.users))  # type: ignore

    def get_first_user(self):
        """Get the first user who used this invitation (for backward compatibility)."""
        users_list = list(self.users)  # type: ignore
        return users_list[0] if users_list else None

    def has_user(self, user):
        """Check if a specific user has used this invitation."""
        return user in list(self.users)  # type: ignore


class Settings(db.Model):
    __tablename__ = "settings"
    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String, unique=True, nullable=False)
    value = db.Column(db.String, nullable=True)

    def __init__(self, **kwargs):
        super().__init__(**kwargs)


class User(db.Model, UserMixin):
    __tablename__ = "user"
    # Ids are never reused: the storefront acts on them long after the fact
    # (refunds, renewal reverts). See migration 20260928_no_id_reuse.
    __table_args__ = {"sqlite_autoincrement": True}
    id = db.Column(db.Integer, primary_key=True)
    token = db.Column(db.String, nullable=False)
    username = db.Column(db.String, nullable=False)
    email = db.Column(db.String, nullable=True)
    code = db.Column(db.String, nullable=False)
    photo = db.Column(db.String, nullable=True)
    expires = db.Column(db.DateTime, nullable=True)
    server_id = db.Column(
        db.Integer, db.ForeignKey("media_server.id", ondelete="CASCADE"), nullable=True
    )
    server = db.relationship(
        "MediaServer",
        backref=db.backref("users", lazy=True, passive_deletes=True),
        passive_deletes=True,
    )
    identity_id = db.Column(db.Integer, db.ForeignKey("identity.id"), nullable=True)
    identity = db.relationship("Identity", backref=db.backref("accounts", lazy=True))
    notes = db.Column(db.Text, nullable=True)
    is_disabled = db.Column(db.Boolean, nullable=False, default=False)
    # True when `is_disabled` was LEARNED rather than done: the credential check
    # found Jellyfin already had the account disabled (a lockout, most likely)
    # and recorded it. Lets a password reset still recognise that lockout.
    # Cleared by any enable or disable sauron makes itself.
    disabled_externally = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )

    # LDAP integration (2025-12)
    is_ldap_user = db.Column(db.Boolean, default=False, nullable=False)

    # Standardized metadata columns
    is_admin = db.Column(db.Boolean, nullable=True, default=False)
    allow_downloads = db.Column(db.Boolean, nullable=True, default=False)
    allow_live_tv = db.Column(db.Boolean, nullable=True, default=False)
    allow_camera_upload = db.Column(db.Boolean, nullable=True, default=False)
    accessible_libraries = db.Column(
        db.Text, nullable=True
    )  # JSON array of library names

    created_at = db.Column(
        db.DateTime, default=lambda: datetime.now(UTC), nullable=True
    )

    # Legacy metadata caching fields (will be phased out)
    library_access_json = db.Column(db.Text, nullable=True)

    # Timestamp of the last "subscription expiring" on-screen notification sent
    # to this user while they were streaming. Used to avoid re-notifying on
    # every scheduler cycle for the same expiry window.
    expiry_notified_at = db.Column(db.DateTime, nullable=True)

    # The Moonbase in-app expiry notice currently shown to this user, and the
    # expiry it was about. `expires` moving past the latter means they renewed
    # and the message is deleted. See app/services/moonbase_expiry_notify.py.
    moonbase_notice_id = db.Column(db.String(64), nullable=True)
    moonbase_notice_expires = db.Column(db.DateTime, nullable=True)
    # True when that notice is the "tu membresía venció" one for a member on the
    # renewal screen, rather than the last-day warning it replaces.
    moonbase_notice_lapsed = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )

    # Set while the account is on the renewal screen: able to sign in, but shown
    # only the "Membresía vencida" library. Holds, as JSON, the policy fields the
    # restriction overrode, which renewal puts back. `is_disabled` is True too —
    # access is cut either way; this says it was cut by restriction rather than
    # by Jellyfin's IsDisabled. See JellyfinClient.restrict_user.
    restricted_policy = db.Column(db.Text, nullable=True)

    # The member's Seerr permissions while they are zeroed for the renewal
    # screen; put back on renewal. See app/services/seerr_access.py.
    seerr_saved_permissions = db.Column(db.Integer, nullable=True)

    def __init__(self, **kwargs):
        super().__init__(**kwargs)

    def get_library_access(self):
        """Get deserialized library access data."""
        import json

        if not self.library_access_json:
            return None
        try:
            return json.loads(self.library_access_json)
        except (json.JSONDecodeError, TypeError):
            return None

    def set_library_access(self, library_access):
        """Set library access data, serializing to JSON."""
        import json

        if library_access is None:
            self.library_access_json = None
        else:
            # Convert UserLibraryAccess objects to dicts if needed
            if (
                isinstance(library_access, list)
                and library_access
                and hasattr(library_access[0], "__dict__")
            ):
                # Convert dataclass objects to dicts
                library_access = [
                    {
                        "library_id": lib.library_id,
                        "library_name": lib.library_name,
                        "has_access": lib.has_access,
                    }
                    for lib in library_access
                ]
            self.library_access_json = json.dumps(library_access)

    def has_cached_metadata(self):
        """Check if user has cached metadata available."""
        return self.library_access_json is not None

    def get_accessible_libraries(self):
        """Get list of accessible library names."""
        import json

        if not self.accessible_libraries:
            return []
        try:
            return json.loads(self.accessible_libraries)
        except (json.JSONDecodeError, TypeError):
            return []

    def set_accessible_libraries(self, libraries: list[str] | None):
        """Set list of accessible library names. None means full access."""
        import json

        if libraries is None or not libraries:
            self.accessible_libraries = None
        else:
            self.accessible_libraries = json.dumps(libraries)

    def update_standardized_metadata(self, details):
        """Update user with standardized metadata from MediaUserDetails."""
        from app.services.media.user_details import MediaUserDetails

        if not isinstance(details, MediaUserDetails):
            return

        skip_library_update = getattr(details, "library_access_unknown", False)

        # Update standardized columns
        self.is_admin = details.is_admin
        self.allow_downloads = getattr(details, "allow_downloads", False)
        self.allow_live_tv = getattr(details, "allow_live_tv", False)
        self.allow_camera_upload = getattr(details, "allow_camera_upload", False)

        if skip_library_update:
            return

        # Extract library names
        if details.library_access is None:
            # Full access - represent as None to display "All libraries"
            self.set_accessible_libraries(None)
        else:
            # Specific library access
            accessible_names = [
                lib.library_name for lib in details.library_access if lib.has_access
            ]
            self.set_accessible_libraries(accessible_names)


# ───────────────────────────────────────────────────────────────────────────────
#  Multi-admin support (2025-07)
# ───────────────────────────────────────────────────────────────────────────────
class AdminAccount(db.Model, UserMixin):
    """Dedicated model for administrator accounts.

    Replaces the legacy single-admin credentials that were stored as plain
    settings rows (``admin_username`` / ``admin_password``).  Each admin has a
    unique *username* and a hashed *password* (scrypt).  Because we inherit
    :class:`flask_login.UserMixin`, instances can be returned directly from
    ``login_user`` / ``user_loader``.
    """

    __tablename__ = "admin_account"

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String, unique=True, nullable=False)
    password_hash = db.Column(db.String, nullable=True)
    created_at = db.Column(
        db.DateTime, default=lambda: datetime.now(UTC), nullable=False
    )

    # LDAP/OIDC authentication fields (2025-12)
    auth_source = db.Column(db.String, nullable=False, default="local")
    external_id = db.Column(db.String, nullable=True)

    # ── helpers ────────────────────────────────────────────────────────────
    def set_password(self, raw_password: str):
        """Hash *raw_password* with *scrypt* and store it."""
        from werkzeug.security import (
            generate_password_hash,  # local import to avoid circular
        )

        self.password_hash = generate_password_hash(raw_password, "scrypt")

    def __init__(self, **kwargs):
        super().__init__(**kwargs)

    def check_password(self, raw_password: str) -> bool:
        """Validate *raw_password* against the stored *password_hash*."""
        if not self.password_hash:
            return False

        from werkzeug.security import (
            check_password_hash,  # local import to avoid circular
        )

        return check_password_hash(self.password_hash, raw_password)


class Notification(db.Model):
    __tablename__ = "notification"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String, nullable=False)
    type = db.Column(db.String, nullable=False)
    url = db.Column(db.String, nullable=False)
    username = db.Column(db.String, nullable=True)
    password = db.Column(db.String, nullable=True)
    channel_id = db.Column(db.Integer, nullable=True)
    telegram_bot_token = db.Column(db.String, nullable=True)
    telegram_chat_id = db.Column(db.String, nullable=True)
    notification_events = db.Column(
        db.String, nullable=False, default=default_subscription
    )

    def __init__(self, **kwargs):
        super().__init__(**kwargs)


class Connection(db.Model):
    """Server-to-server mapping for external integrations.

    Allows mapping specific media servers to specific external services,
    enabling per-server automation: invite from Server X → invite to Service X.
    Supports multiple connection types with varying requirements.
    """

    __tablename__ = "ombi_connection"
    id = db.Column(db.Integer, primary_key=True)
    connection_type = db.Column(
        db.String, nullable=False, default="ombi"
    )  # 'ombi' or 'overseerr'
    name = db.Column(db.String, nullable=False)
    url = db.Column(db.String, nullable=True)  # Optional for info-only connections
    api_key = db.Column(db.String, nullable=True)  # Optional for info-only connections
    media_server_id = db.Column(
        db.Integer, db.ForeignKey("media_server.id", ondelete="CASCADE"), nullable=False
    )
    created_at = db.Column(
        db.DateTime, default=lambda: datetime.now(UTC), nullable=False
    )
    updated_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

    # Relationships
    media_server = db.relationship(
        "MediaServer",
        backref=db.backref("connections", lazy=True, passive_deletes=True),
        passive_deletes=True,
    )

    def __init__(self, **kwargs):
        super().__init__(**kwargs)


class AdminUser(UserMixin):
    id = "admin"

    @property
    def username(self):
        setting = Settings.query.filter_by(key="admin_username").first()
        return setting.value if setting else None


class MediaServer(db.Model):
    __tablename__ = "media_server"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String, nullable=False)
    server_type = db.Column(db.String, nullable=False)  # plex, jellyfin, emby, etc.
    url = db.Column(db.String, nullable=False)
    api_key = db.Column(db.String, nullable=True)
    external_url = db.Column(db.String, nullable=True)  # Optional public address

    # Universal media server toggles (work for all server types)
    allow_downloads = db.Column(db.Boolean, default=False, nullable=False)
    allow_live_tv = db.Column(db.Boolean, default=False, nullable=False)
    allow_mobile_uploads = db.Column(db.Boolean, default=False, nullable=False)

    # Whether the connection credentials were validated successfully
    verified = db.Column(db.Boolean, default=False, nullable=False)

    created_at = db.Column(
        db.DateTime, default=lambda: datetime.now(UTC), nullable=False
    )

    # Reverse relationship for multi-server invites
    invites = db.relationship(
        "Invitation",
        secondary=invitation_servers,
        back_populates="servers",
    )
    historical_import_jobs = db.relationship(
        "HistoricalImportJob",
        back_populates="server",
        lazy="selectin",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    def __init__(self, **kwargs):
        super().__init__(**kwargs)


class Library(db.Model):
    __tablename__ = "library"

    id = db.Column(db.Integer, primary_key=True)
    external_id = db.Column(db.String, nullable=False)  # e.g. Plex folder ID
    name = db.Column(db.String, nullable=False)
    enabled = db.Column(db.Boolean, default=True, nullable=False)
    server_id = db.Column(
        db.Integer, db.ForeignKey("media_server.id", ondelete="CASCADE"), nullable=True
    )
    server = db.relationship(
        "MediaServer",
        backref=db.backref("libraries", lazy=True, passive_deletes=True),
        passive_deletes=True,
    )

    # backref gives Invitation.libraries automatically
    invites = db.relationship(
        "Invitation",
        secondary=invite_libraries,
        back_populates="libraries",
    )

    __table_args__ = (
        db.UniqueConstraint(
            "external_id", "server_id", name="uq_library_external_server"
        ),
    )

    def __init__(self, **kwargs):
        super().__init__(**kwargs)


class Identity(db.Model):
    __tablename__ = "identity"
    id = db.Column(db.Integer, primary_key=True)
    primary_email = db.Column(db.String, nullable=True)
    primary_username = db.Column(db.String, nullable=True)
    nickname = db.Column(db.String, nullable=True)
    created_at = db.Column(
        db.DateTime, default=lambda: datetime.now(UTC), nullable=False
    )

    def __init__(self, **kwargs):
        super().__init__(**kwargs)


class WizardStep(db.Model):
    """Markdown wizard page stored in the database instead of loose files.

    Each *server_type* (plex, jellyfin, …) owns an ordered list of steps with
    an integer *position* starting at 0.  A `(server_type, category, position)` unique
    constraint guarantees a stable order without gaps within each category.

    The *category* field distinguishes between 'pre_invite' (shown before invitation
    acceptance) and 'post_invite' (shown after invitation acceptance) steps.
    """

    __tablename__ = "wizard_step"

    id = db.Column(db.Integer, primary_key=True)

    # Target backend this step is meant for (plex / emby / etc.)
    server_type = db.Column(db.String, nullable=False)

    # Category: 'pre_invite' or 'post_invite' - determines when step is shown
    category = db.Column(
        db.String,
        nullable=False,
        default="post_invite",
        server_default="post_invite",
    )

    # Sort index within the server group and category – lower numbers appear first
    position = db.Column(db.Integer, nullable=False)

    # Optional page title – if omitted we will derive it from the first H1 in
    # the markdown when serving the wizard.
    title = db.Column(db.String, nullable=True)

    # Markdown source (front-end will render client-side preview)
    markdown = db.Column(db.Text, nullable=False)

    # List of setting keys that must evaluate to truthy for the step to show.
    # Mirrors the existing `requires:` front-matter array in the legacy files.
    requires = db.Column(db.JSON, nullable=True)

    # New: require explicit user interaction before enabling Next
    require_interaction = db.Column(db.Boolean, default=False, nullable=True)

    created_at = db.Column(
        db.DateTime, default=lambda: datetime.now(UTC), nullable=False
    )
    updated_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

    __table_args__ = (
        db.UniqueConstraint(
            "server_type", "category", "position", name="uq_step_server_category_pos"
        ),
    )

    def __init__(self, **kwargs):
        super().__init__(**kwargs)

    # ── convenience helpers ─────────────────────────────────────────────
    def to_dict(self):
        """Return serialisable representation (for JSON responses)."""
        return {
            "id": self.id,
            "server_type": self.server_type,
            "category": self.category,
            "position": self.position,
            "title": self.title,
            "markdown": self.markdown,
            "requires": self.requires or [],
            "require_interaction": bool(self.require_interaction or False),
        }


# ───────────────────────────────────────────────────────────────────────────────
# New models powering custom "Wizard Bundles" (2025-07)
# ───────────────────────────────────────────────────────────────────────────────
class WizardBundle(db.Model):
    """A named collection of WizardStep pages shown in fixed order."""

    __tablename__ = "wizard_bundle"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String, nullable=False)
    description = db.Column(db.String, nullable=True)

    # Ordered list of steps belonging to this bundle
    steps = db.relationship(
        "WizardBundleStep",
        back_populates="bundle",
        cascade="all, delete-orphan",
        order_by="WizardBundleStep.position",
    )

    def __init__(self, **kwargs):
        super().__init__(**kwargs)


class WizardBundleStep(db.Model):
    """Mapping table assigning a WizardStep to a Bundle at a given position."""

    __tablename__ = "wizard_bundle_step"

    id = db.Column(db.Integer, primary_key=True)
    bundle_id = db.Column(
        db.Integer,
        db.ForeignKey("wizard_bundle.id", ondelete="CASCADE"),
        nullable=False,
    )
    step_id = db.Column(
        db.Integer, db.ForeignKey("wizard_step.id", ondelete="CASCADE"), nullable=False
    )
    position = db.Column(db.Integer, nullable=False)

    # Relationships
    bundle = db.relationship("WizardBundle", back_populates="steps")
    step = db.relationship("WizardStep")

    __table_args__ = (
        db.UniqueConstraint("bundle_id", "position", name="uq_bundle_pos"),
    )

    def __init__(self, **kwargs):
        super().__init__(**kwargs)


class WebAuthnCredential(db.Model):
    """WebAuthn credential storage for passkey authentication."""

    __tablename__ = "webauthn_credential"

    id = db.Column(db.Integer, primary_key=True)
    admin_account_id = db.Column(
        db.Integer, db.ForeignKey("admin_account.id"), nullable=False
    )
    credential_id = db.Column(db.LargeBinary, nullable=False, unique=True)
    public_key = db.Column(db.LargeBinary, nullable=False)
    sign_count = db.Column(db.Integer, default=0, nullable=False)
    name = db.Column(db.String, nullable=False)
    created_at = db.Column(
        db.DateTime, default=lambda: datetime.now(UTC), nullable=False
    )
    last_used_at = db.Column(db.DateTime, nullable=True)

    admin_account = db.relationship(
        "AdminAccount",
        backref=db.backref(
            "webauthn_credentials", lazy=True, cascade="all, delete-orphan"
        ),
    )

    def __init__(self, **kwargs):
        super().__init__(**kwargs)


class ApiKey(db.Model):
    """API keys for external access to Wizarr's API endpoints."""

    __tablename__ = "api_key"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String, nullable=False)  # User-friendly name for the key
    key_hash = db.Column(db.String, nullable=False, unique=True)  # Hashed API key
    created_at = db.Column(
        db.DateTime, default=lambda: datetime.now(UTC), nullable=False
    )
    last_used_at = db.Column(db.DateTime, nullable=True)
    created_by_id = db.Column(
        db.Integer, db.ForeignKey("admin_account.id"), nullable=False
    )
    created_by = db.relationship(
        "AdminAccount", backref=db.backref("api_keys", lazy=True)
    )
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    def __init__(self, **kwargs):
        super().__init__(**kwargs)


class PasswordResetToken(db.Model):
    """Password reset tokens for media server users."""

    __tablename__ = "password_reset_token"

    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String, nullable=False, unique=True)  # Reset token code
    user_id = db.Column(
        db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False
    )
    user = db.relationship(
        "User",
        backref=db.backref(
            "reset_tokens",
            lazy=True,
            cascade="all, delete-orphan",
            passive_deletes=True,
        ),
    )
    created_at = db.Column(
        db.DateTime, default=lambda: datetime.now(UTC), nullable=False
    )
    expires_at = db.Column(db.DateTime, nullable=False)  # Token expiry (24 hours)
    used = db.Column(db.Boolean, default=False, nullable=False)
    used_at = db.Column(db.DateTime, nullable=True)

    def __init__(self, **kwargs):
        super().__init__(**kwargs)

    def is_valid(self):
        """Check if token is still valid (not used and not expired)."""
        if self.used:
            return False
        now = datetime.now(UTC)
        expires_aware = (
            self.expires_at.replace(tzinfo=UTC)
            if self.expires_at.tzinfo is None
            else self.expires_at
        )
        return expires_aware > now


class SyncHandoff(db.Model):
    """One-time link from the storefront's "Sincronizar" into Quick Connect.

    The storefront proves the member's password, then mints one of these
    through the API; the browser spends it at ``/sync/<token>``. Only the
    SHA-256 of the token is stored, so a copy of this table cannot be replayed.
    Single use is enforced by a conditional UPDATE on ``used_at`` (see
    app/services/sync_handoff.py), which holds across workers.

    Times are naive UTC, like ``User.expires``.
    """

    __tablename__ = "sync_handoff"

    id = db.Column(db.Integer, primary_key=True)
    token_hash = db.Column(db.String(64), nullable=False, unique=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    created_at = db.Column(db.DateTime, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False)
    used_at = db.Column(db.DateTime, nullable=True)


class ExpiredUser(db.Model):
    """Track users that have been deleted due to expiry for monitoring and restoration."""

    __tablename__ = "expired_user"

    id = db.Column(db.Integer, primary_key=True)
    original_user_id = db.Column(db.Integer, nullable=False)  # Original User.id
    username = db.Column(db.String, nullable=False)
    email = db.Column(db.String, nullable=True)
    invitation_code = db.Column(db.String, nullable=True)
    server_id = db.Column(
        db.Integer, db.ForeignKey("media_server.id", ondelete="CASCADE"), nullable=True
    )
    server = db.relationship(
        "MediaServer",
        backref=db.backref("expired_users", lazy=True, passive_deletes=True),
        passive_deletes=True,
    )
    expired_at = db.Column(
        db.DateTime, nullable=False
    )  # When user was supposed to expire
    deleted_at = db.Column(
        db.DateTime, default=lambda: datetime.now(UTC), nullable=False
    )  # When user was actually deleted

    def __init__(self, **kwargs):
        super().__init__(**kwargs)


class ActivitySession(db.Model):
    __tablename__ = "activity_session"

    id = db.Column(db.Integer, primary_key=True)
    server_id = db.Column(
        db.Integer, db.ForeignKey("media_server.id", ondelete="CASCADE"), nullable=False
    )
    session_id = db.Column(db.String, nullable=False, index=True)
    reference_id = db.Column(db.Integer, nullable=True, index=True)
    user_name = db.Column(db.String, nullable=False, index=True)
    user_id = db.Column(db.String, nullable=True)
    media_title = db.Column(db.String, nullable=False)
    media_type = db.Column(db.String, nullable=True, index=True)
    media_id = db.Column(db.String, nullable=True)
    series_name = db.Column(db.String, nullable=True)
    season_number = db.Column(db.Integer, nullable=True)
    episode_number = db.Column(db.Integer, nullable=True)
    started_at = db.Column(
        db.DateTime, nullable=False, index=True, default=lambda: datetime.now(UTC)
    )
    active = db.Column(db.Boolean, nullable=False, default=True, index=True)
    duration_ms = db.Column(db.BigInteger, nullable=True)
    device_name = db.Column(db.String, nullable=True)
    client_name = db.Column(db.String, nullable=True)
    ip_address = db.Column(db.String, nullable=True)
    platform = db.Column(db.String, nullable=True)
    player_version = db.Column(db.String, nullable=True)
    transcoding_info = db.Column(db.Text, nullable=True)
    session_metadata = db.Column(db.Text, nullable=True)
    artwork_url = db.Column(db.String, nullable=True)
    thumbnail_url = db.Column(db.String, nullable=True)
    wizarr_user_id = db.Column(
        db.Integer,
        db.ForeignKey("user.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    wizarr_identity_id = db.Column(
        db.Integer, db.ForeignKey("identity.id"), nullable=True, index=True
    )
    created_at = db.Column(
        db.DateTime, default=lambda: datetime.now(UTC), nullable=False
    )
    updated_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

    server = db.relationship(
        "MediaServer",
        backref=db.backref("activity_sessions", lazy=True, passive_deletes=True),
        passive_deletes=True,
    )
    snapshots = db.relationship(
        "ActivitySnapshot",
        backref=db.backref("session", passive_deletes=True),
        lazy=True,
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    wizarr_user = db.relationship("User", foreign_keys=[wizarr_user_id], lazy="joined")
    wizarr_identity = db.relationship(
        "Identity", foreign_keys=[wizarr_identity_id], lazy="joined"
    )

    __table_args__ = (
        db.Index("ix_activity_session_server_started", "server_id", "started_at"),
        db.Index("ix_activity_session_user_started", "user_name", "started_at"),
    )

    def get_transcoding_info(self) -> dict[str, Any]:
        if not self.transcoding_info:
            return {}
        try:
            return json.loads(self.transcoding_info)
        except (json.JSONDecodeError, TypeError):
            return {}

    def set_transcoding_info(self, info: dict[str, Any]):
        if info is None:
            self.transcoding_info = None
        else:
            self.transcoding_info = json.dumps(info, default=str)

    def get_metadata(self) -> dict[str, Any]:
        if not self.session_metadata:
            return {}
        try:
            return json.loads(self.session_metadata)
        except (json.JSONDecodeError, TypeError):
            return {}

    def set_metadata(self, metadata: dict[str, Any]):
        if metadata is None:
            self.session_metadata = None
        else:
            self.session_metadata = json.dumps(metadata, default=str)

    @property
    def duration_minutes(self) -> float | None:
        if self.duration_ms is None:
            return None
        return self.duration_ms / (1000 * 60)

    @property
    def is_active(self) -> bool:
        return bool(self.active)

    @property
    def display_duration_seconds(self) -> int | None:
        if self.duration_ms:
            return max(int(self.duration_ms // 1000), 0)
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "server_id": self.server_id,
            "session_id": self.session_id,
            "user_name": self.user_name,
            "user_id": self.user_id,
            "media_title": self.media_title,
            "media_type": self.media_type,
            "media_id": self.media_id,
            "series_name": self.series_name,
            "season_number": self.season_number,
            "episode_number": self.episode_number,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "duration_ms": self.duration_ms,
            "device_name": self.device_name,
            "client_name": self.client_name,
            "ip_address": self.ip_address,
            "platform": self.platform,
            "player_version": self.player_version,
            "transcoding_info": self.get_transcoding_info(),
            "metadata": self.get_metadata(),
            "artwork_url": self.artwork_url,
            "thumbnail_url": self.thumbnail_url,
            "duration_minutes": self.duration_minutes,
            "display_duration_seconds": self.display_duration_seconds,
            "is_active": self.is_active,
            "active": bool(self.active),
            "wizarr_user_id": self.wizarr_user_id,
            "wizarr_identity_id": self.wizarr_identity_id,
            "display_user_name": self.display_user_name,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }

    @property
    def display_user_name(self) -> str:
        if hasattr(self, "_resolved_identity_name") and self._resolved_identity_name:
            return self._resolved_identity_name

        identity = None
        if self.wizarr_identity:
            identity = self.wizarr_identity
        elif getattr(self, "wizarr_user", None) and getattr(
            self.wizarr_user, "identity", None
        ):
            identity = self.wizarr_user.identity

        if identity:
            return identity.nickname or identity.primary_username or self.user_name

        return self.user_name

    def is_valid_for_statistics(self) -> bool:
        """
        Check if session has complete data for statistics (Tautulli-inspired).

        Returns False if critical fields contain "Unknown" values, allowing
        queries to filter out incomplete sessions from statistics and dashboards.

        This follows Tautulli's approach of dual persistence: all sessions are
        captured immediately, but only validated sessions are used for analytics.

        Note: device_name can be NULL for historical imports, so we allow NULL
        but exclude "Unknown" string values.
        """
        # Check if critical fields are Unknown
        unknown_values = {"unknown", "unknown user", "unknown device"}

        if not self.user_name or self.user_name.lower() in unknown_values:
            return False

        if not self.media_title or self.media_title.lower() in unknown_values:
            return False

        # Device name can be NULL for historical imports
        if self.device_name:
            return self.device_name.lower() not in unknown_values
        return True


class HistoricalImportJob(db.Model):
    __tablename__ = "historical_import_job"

    id = db.Column(db.Integer, primary_key=True)
    server_id = db.Column(
        db.Integer,
        db.ForeignKey("media_server.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    days_back = db.Column(db.Integer, nullable=False)
    max_results = db.Column(db.Integer, nullable=True)
    status = db.Column(db.String(32), nullable=False, default="queued", index=True)
    total_fetched = db.Column(db.Integer, nullable=False, default=0)
    total_processed = db.Column(db.Integer, nullable=False, default=0)
    total_stored = db.Column(db.Integer, nullable=False, default=0)
    error_message = db.Column(db.Text, nullable=True)
    created_at = db.Column(
        db.DateTime, default=lambda: datetime.now(UTC), nullable=False
    )
    started_at = db.Column(db.DateTime, nullable=True)
    finished_at = db.Column(db.DateTime, nullable=True)
    updated_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

    server = db.relationship(
        "MediaServer",
        back_populates="historical_import_jobs",
        lazy="joined",
        passive_deletes=True,
    )

    __table_args__ = (
        db.Index("ix_historical_import_job_server_status", "server_id", "status"),
    )

    STATUS_QUEUED = "queued"
    STATUS_RUNNING = "running"
    STATUS_COMPLETED = "completed"
    STATUS_FAILED = "failed"

    def __init__(self, **kwargs):
        super().__init__(**kwargs)

    @property
    def progress_percent(self) -> int:
        if self.total_fetched and self.total_fetched > 0:
            return max(
                0,
                min(
                    100,
                    int((self.total_processed / max(self.total_fetched, 1)) * 100),
                ),
            )
        return 0

    @property
    def is_active(self) -> bool:
        return self.status in {self.STATUS_RUNNING, self.STATUS_QUEUED}

    @property
    def status_label(self) -> str:
        return self.status.replace("_", " ").title()


class ActivitySnapshot(db.Model):
    __tablename__ = "activity_snapshot"

    id = db.Column(db.Integer, primary_key=True)
    session_id = db.Column(
        db.Integer,
        db.ForeignKey("activity_session.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    timestamp = db.Column(
        db.DateTime, nullable=False, index=True, default=lambda: datetime.now(UTC)
    )
    position_ms = db.Column(db.BigInteger, nullable=True)
    state = db.Column(db.String, nullable=False, index=True)
    transcoding_details = db.Column(db.Text, nullable=True)
    bandwidth_kbps = db.Column(db.Integer, nullable=True)
    quality = db.Column(db.String, nullable=True)
    subtitle_stream = db.Column(db.String, nullable=True)
    audio_stream = db.Column(db.String, nullable=True)
    created_at = db.Column(
        db.DateTime, default=lambda: datetime.now(UTC), nullable=False
    )

    __table_args__ = (
        db.Index("ix_activity_snapshot_session_timestamp", "session_id", "timestamp"),
    )

    def get_transcoding_details(self) -> dict[str, Any]:
        if not self.transcoding_details:
            return {}
        try:
            return json.loads(self.transcoding_details)
        except (json.JSONDecodeError, TypeError):
            return {}

    def set_transcoding_details(self, details: dict[str, Any]):
        if details is None:
            self.transcoding_details = None
        else:
            self.transcoding_details = json.dumps(details, default=str)

    @property
    def position_minutes(self) -> float | None:
        if self.position_ms is None:
            return None
        return self.position_ms / (1000 * 60)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "session_id": self.session_id,
            "timestamp": self.timestamp.isoformat() if self.timestamp else None,
            "position_ms": self.position_ms,
            "state": self.state,
            "transcoding_details": self.get_transcoding_details(),
            "bandwidth_kbps": self.bandwidth_kbps,
            "quality": self.quality,
            "subtitle_stream": self.subtitle_stream,
            "audio_stream": self.audio_stream,
            "position_minutes": self.position_minutes,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


# ────────────────────────────────────────────────────────────────────────────
# LDAP/OIDC Integration Models (2025-12)
# ────────────────────────────────────────────────────────────────────────────


class LDAPConfiguration(db.Model):
    """LDAP server configuration for authentication and user management."""

    __tablename__ = "ldap_configuration"

    id = db.Column(db.Integer, primary_key=True)
    enabled = db.Column(db.Boolean, default=False, nullable=False)

    # Connection settings
    server_url = db.Column(db.String, nullable=False)
    use_tls = db.Column(db.Boolean, default=True, nullable=False)
    verify_cert = db.Column(db.Boolean, default=True, nullable=False)

    # Service account for user creation
    service_account_dn = db.Column(db.String, nullable=True)
    service_account_password_encrypted = db.Column(db.String, nullable=True)

    # User search settings
    user_base_dn = db.Column(db.String, nullable=False)
    user_search_filter = db.Column(
        db.String, nullable=False, default="(uid={username})"
    )
    user_object_class = db.Column(db.String, nullable=False, default="inetOrgPerson")

    # User attribute mappings
    username_attribute = db.Column(db.String, nullable=False, default="uid")
    email_attribute = db.Column(db.String, nullable=False, default="mail")

    # Group settings
    group_base_dn = db.Column(db.String, nullable=True)
    group_object_class = db.Column(db.String, nullable=False, default="groupOfNames")
    group_member_attribute = db.Column(db.String, nullable=False, default="member")

    # Admin authentication settings
    admin_group_dn = db.Column(db.String, nullable=True)
    allow_admin_bind = db.Column(db.Boolean, default=False, nullable=False)

    created_at = db.Column(
        db.DateTime, default=lambda: datetime.now(UTC), nullable=False
    )
    updated_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )


class LDAPGroup(db.Model):
    """LDAP groups available for invitation assignment."""

    __tablename__ = "ldap_group"

    id = db.Column(db.Integer, primary_key=True)
    dn = db.Column(db.String, nullable=False, unique=True)
    cn = db.Column(db.String, nullable=False)
    description = db.Column(db.String, nullable=True)
    enabled = db.Column(db.Boolean, default=True, nullable=False)

    created_at = db.Column(
        db.DateTime, default=lambda: datetime.now(UTC), nullable=False
    )
    updated_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )


class StripeEvent(db.Model):
    """A Stripe event mirrored into sauron for monitoring and dispute defence.

    Stripe keeps events for 30 days; this table is the durable archive. Rows are
    written by the polling sync (``app.services.stripe_events``), never by a
    webhook — sauron reads the Events API and is not on Stripe's delivery path.

    The columns above ``payload`` are denormalised *out of* the raw event so the
    UI can filter and sort without parsing JSON on every row. ``payload`` always
    holds the untouched event, so nothing is lost to a denormalisation gap.
    """

    __tablename__ = "stripe_event"

    id = db.Column(db.Integer, primary_key=True)

    # Stripe's own event id (evt_...). UNIQUE — this is the idempotency key that
    # makes re-syncing an overlapping window a no-op.
    stripe_event_id = db.Column(db.String, nullable=False, unique=True, index=True)

    type = db.Column(db.String, nullable=False, index=True)
    # Coarse bucket derived from `type` (payment/refund/dispute/fraud/...), so
    # the UI can group without hardcoding the full type list in a template.
    category = db.Column(db.String, nullable=False, index=True)
    # info | warning | error | critical — drives colour and the action queue.
    severity = db.Column(db.String, nullable=False, index=True)

    created_at_stripe = db.Column(db.DateTime, nullable=False, index=True)
    # Test-mode and live-mode events land in the same table; every query filters
    # on this so sandbox traffic can never be mistaken for real money.
    livemode = db.Column(db.Boolean, nullable=False, default=False, index=True)
    api_version = db.Column(db.String, nullable=True)

    # --- Correlation keys -------------------------------------------------
    # The id of the object the event carries (cs_/pi_/ch_/dp_/re_...).
    object_id = db.Column(db.String, nullable=True, index=True)
    # PaymentIntent is the spine: checkout, charge, refund and dispute events on
    # the same purchase all resolve back to it.
    payment_intent_id = db.Column(db.String, nullable=True, index=True)
    charge_id = db.Column(db.String, nullable=True, index=True)
    customer_email = db.Column(db.String, nullable=True, index=True)

    amount = db.Column(db.BigInteger, nullable=True)  # smallest currency unit
    currency = db.Column(db.String, nullable=True)
    status = db.Column(db.String, nullable=True, index=True)

    # --- Failure detail ---------------------------------------------------
    error_code = db.Column(db.String, nullable=True)
    error_message = db.Column(db.Text, nullable=True)

    # --- Dispute detail ---------------------------------------------------
    dispute_reason = db.Column(db.String, nullable=True)
    # The response deadline. This is what orders the action queue — a dispute
    # you never answer is a dispute you lose by default.
    dispute_due_by = db.Column(db.DateTime, nullable=True, index=True)
    # Visa network reason code; "10.4" is the one eligible for CE 3.0.
    network_reason_code = db.Column(db.String, nullable=True)

    # --- Resolved link into sauron's own data -----------------------------
    # Populated by app.services.stripe_evidence. Nullable on purpose: an event
    # that cannot be matched is shown as unmatched rather than hidden.
    wizarr_user_id = db.Column(
        db.Integer,
        db.ForeignKey("user.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    invitation_id = db.Column(
        db.Integer,
        db.ForeignKey("invitation.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    payload = db.Column(db.Text, nullable=True)  # raw event JSON
    ingested_at = db.Column(
        db.DateTime, default=lambda: datetime.now(UTC), nullable=False
    )

    wizarr_user = db.relationship("User", foreign_keys=[wizarr_user_id])
    invitation = db.relationship("Invitation", foreign_keys=[invitation_id])

    def __init__(self, **kwargs):
        super().__init__(**kwargs)

    @property
    def payload_dict(self) -> dict[str, Any]:
        """Raw event as a dict, or ``{}`` when absent/corrupt.

        Never raises: this feeds a detail template, and a single bad row must
        not take the page down.
        """
        if not self.payload:
            return {}
        try:
            parsed = json.loads(self.payload)
        except (ValueError, TypeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    @property
    def ce3_eligibility(self) -> str:
        """Stripe's CE 3.0 verdict: "confirmed" / "unconfirmed" / "not_applicable".

        Delegates so the queue badge, the evidence packet and the dispute alert
        all read one definition. Deriving it separately per surface is how the
        list ended up announcing an eligibility the packet could not support.

        Imported lazily: the service imports this module.
        """
        from app.services.stripe_evidence import ce3_eligibility

        return ce3_eligibility(self)

    def __repr__(self) -> str:
        return f"<StripeEvent {self.stripe_event_id} {self.type}>"


class ResendEmail(db.Model):
    """One outbound email attempt made through Resend.

    sauron keeps its own log instead of leaning on Resend's dashboard for two
    reasons: the free tier retains data for only 30 days, and a send-only
    restricted API key gets ``restricted_api_key`` (401) when asked to read
    ``GET /emails/{id}`` — so the send-time result is the only status sauron can
    be sure of. This table is that durable record.

    It is also what the Activity > Resend tab counts against the free-tier caps
    (100/day, 3.000/month): Resend does not expose a quota endpoint, so the
    local count is the only usage figure available before a 429 arrives.
    """

    __tablename__ = "resend_email"

    id = db.Column(db.Integer, primary_key=True)

    to_address = db.Column(db.String, nullable=False, index=True)
    subject = db.Column(db.String, nullable=True)
    # password_reset | test — what the send was for, so a quota spike can be
    # attributed to real user traffic rather than an admin hammering "test".
    kind = db.Column(db.String, nullable=False, index=True)
    # sent | failed
    status = db.Column(db.String, nullable=False, index=True)

    # Resend's own id (uuid) on success. Nullable: a rejected request has none.
    resend_id = db.Column(db.String, nullable=True, index=True)

    # Resend's error `name` (rate_limit_exceeded, daily_quota_exceeded, ...) and
    # its message, kept verbatim. The tab shows these unchanged — a paraphrased
    # provider error is a support ticket nobody can answer.
    error_code = db.Column(db.String, nullable=True)
    error_message = db.Column(db.Text, nullable=True)

    # Which sauron account the mail was about. SET NULL, not CASCADE: deleting a
    # user must not erase the record that a reset link was mailed to them.
    user_id = db.Column(
        db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"), nullable=True
    )
    user = db.relationship("User", backref=db.backref("resend_emails", lazy=True))

    created_at = db.Column(
        db.DateTime, default=lambda: datetime.now(UTC), nullable=False, index=True
    )

    def __init__(self, **kwargs):
        super().__init__(**kwargs)

    def __repr__(self) -> str:
        return f"<ResendEmail {self.kind} {self.to_address} {self.status}>"
