import os
import re

from flask import current_app, request, session
from flask_apscheduler import APScheduler
from flask_babel import Babel
from flask_htmx import HTMX
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_login import LoginManager
from flask_migrate import Migrate
from flask_restx import Api
from flask_session import Session
from flask_sqlalchemy import SQLAlchemy
from flask_wtf.csrf import CSRFProtect

# Instantiate extensions
db = SQLAlchemy()
# FlaskForm validates its own token, but two thirds of the mutating routes read
# request.form / HTMX JSON directly and were unprotected without this.
csrf = CSRFProtect()
babel = Babel()
sess = Session()
scheduler = APScheduler()
htmx = HTMX()
login_manager = LoginManager()
migrate = Migrate()
limiter = Limiter(
    key_func=get_remote_address,
    default_limits=[],  # No default limits; routes opt in via @limiter.limit
    # NOTE: "memory://" is per-process, so N worker processes multiply every
    # declared limit by N. gunicorn.conf.py runs a single gthread worker by
    # default, which keeps the counters exact: threads share the process memory,
    # and limits' MemoryStorage guards each key with its own RLock. Raising
    # GUNICORN_WORKERS above 1 brings the multiplier back -- point
    # RATELIMIT_STORAGE_URI at Redis (or another shared backend) if you do.
    storage_uri=os.getenv("RATELIMIT_STORAGE_URI", "memory://"),
    enabled=True,
)

_LIMIT_RE = re.compile(r"^\s*(\d+)\s+(per|/)\s*(.+)$", re.IGNORECASE)


def _worker_count() -> int:
    """Number of gunicorn worker *processes*, mirroring gunicorn.conf.py.

    Threads deliberately do not count: they share the process memory, so
    ``memory://`` counters stay correct across them. Only separate processes
    fragment the counters.

    The default must match gunicorn.conf.py. If it drifts higher, ``scaled_limit``
    divides limits that were never multiplied and every endpoint silently becomes
    stricter than declared. ``test_worker_count_default_matches_gunicorn_config``
    pins the two together.
    """
    try:
        return int(os.getenv("GUNICORN_WORKERS", "1"))
    except ValueError:
        return 1


def _storage_is_shared() -> bool:
    """True when rate-limit counters are shared across processes."""
    uri = os.getenv("RATELIMIT_STORAGE_URI", "memory://")
    return not uri.startswith("memory://")


def scaled_limit(limit_string: str):
    """Scale a rate limit down by the worker count, for per-process storage.

    Inert on the default deployment (one gthread worker), where the declared
    limit is already exact. It exists for anyone who raises GUNICORN_WORKERS
    without also configuring shared storage.

    ``memory://`` counters live inside a single worker, so N workers multiply
    every declared limit by N. Dividing here keeps the *aggregate* close to
    what was intended. The tradeoff is real: a client that happens to land on
    one worker only gets its share, so a "10 per minute" login limit becomes 3
    for that client. That is the right side to err on for authentication.

    Returns a callable because Flask-Limiter evaluates limits per request,
    which keeps this responsive to configuration instead of import order.
    No-op when storage is shared or scaling is turned off.
    """

    def _resolve() -> str:
        if os.getenv("RATELIMIT_SCALE_BY_WORKERS", "true").lower() not in (
            "true",
            "1",
            "yes",
            "on",
        ):
            return limit_string

        if _storage_is_shared():
            return limit_string

        workers = _worker_count()
        if workers <= 1:
            return limit_string

        match = _LIMIT_RE.match(limit_string)
        if not match:
            return limit_string

        amount, separator, period = match.groups()
        # Round to nearest rather than floor: for "10 per minute" over 4
        # workers, 3 keeps the aggregate at 12 (close to the declared 10),
        # where flooring to 2 would give 8 and reject legitimate traffic.
        scaled = max(1, int(int(amount) / workers + 0.5))
        joiner = " per " if separator.lower() == "per" else "/"
        return f"{scaled}{joiner}{period}"

    return _resolve


def warn_on_unshared_rate_limit_storage(app) -> bool:
    """Log an error when rate limits are per-process across several workers.

    Returns True when the deployment is affected, so callers and tests can
    act on it.
    """
    if _storage_is_shared():
        return False

    workers = _worker_count()
    if workers <= 1:
        return False

    app.logger.error(
        "Rate limiting uses per-process memory storage across %d gunicorn "
        "workers, so every declared limit is effectively multiplied by %d. "
        "Limits are being scaled down to compensate (disable with "
        "RATELIMIT_SCALE_BY_WORKERS=false), but for a hard, accurate limit "
        "set RATELIMIT_STORAGE_URI to a shared backend such as "
        "redis://host:6379.",
        workers,
        workers,
    )
    return True


# Initialize Flask-RESTX API with OpenAPI configuration
# This will be initialized later with the blueprint in api_routes.py
api = Api(
    title="Wizarr API",
    version="2.2.1",
    description="Multi-server invitation manager for Plex, Jellyfin, Emby & AudiobookShelf",
    doc="/docs/",  # Swagger UI will be available at /api/docs/
    validate=True,
    ordered=True,
)

# Define API key security scheme for OpenAPI
api.authorizations = {
    "apikey": {
        "type": "apiKey",
        "in": "header",
        "name": "X-API-Key",
        "description": "API key required for all endpoints",
    }
}


def scheduler_disabled_by_config() -> bool:
    """Whether this deployment deliberately runs without a scheduler.

    Separate from the pytest/alembic detection below because the two mean
    different things to the watchdog: a tooling process does not serve /health,
    but an operator who set this switch still does — and must not be told every
    hour that the sync is broken, nor have the scheduler started behind their
    back. The stored Stripe settings cannot tell the difference on their own:
    the key and the enabled flag live in the database and stay switched on.
    """
    return os.getenv("FLASK_SKIP_SCHEDULER") == "true" or os.getenv(
        "WIZARR_DISABLE_SCHEDULER", "false"
    ).lower() in ("true", "1", "yes")


# Initialize with app
def init_extensions(app):
    """Initialize Flask extensions with clean separation of concerns."""
    # Core extensions initialization
    sess.init_app(app)
    csrf.init_app(app)
    babel.init_app(app, locale_selector=_select_locale)

    # Scheduler initialization - Flask-APScheduler handles Gunicorn properly
    should_skip_scheduler = (
        "pytest" in os.getenv("_", "")
        or os.getenv("PYTEST_CURRENT_TEST")
        or "alembic" in os.getenv("_", "")
        or any("alembic" in str(arg).lower() for arg in __import__("sys").argv)
        or any(
            "db" in str(arg) and ("upgrade" in str(arg) or "migrate" in str(arg))
            for arg in __import__("sys").argv
        )
        or scheduler_disabled_by_config()
    )

    htmx.init_app(app)
    login_manager.init_app(app)
    login_manager.login_view = "auth.login"  # type: ignore
    db.init_app(app)

    # Enable SQLite WAL mode for concurrent writes
    _configure_sqlite_for_concurrency(app)

    migrate.init_app(app, db)
    limiter.init_app(app)
    warn_on_unshared_rate_limit_storage(app)
    # Flask-RESTX API will be initialized with the blueprint

    # Scheduled jobs go up LAST, after db.init_app above. Registering them
    # earlier looks harmless and is not: every job whose interval or enabled
    # flag lives in the database reads it at registration time, and until
    # SQLAlchemy is bound to this app that read raises
    # "The current Flask app is not registered with this 'SQLAlchemy'
    # instance". Pushing an app context does NOT help — the Stripe block did
    # push one and failed anyway. It cost two days of a dead dispute feed and
    # took the LDAP sync with it.
    if not should_skip_scheduler:
        # Configure Flask-APScheduler for Gunicorn compatibility
        app.config["SCHEDULER_API_ENABLED"] = False  # Disable API for security
        app.config["SCHEDULER_JOBSTORE_URL"] = app.config.get("SQLALCHEMY_DATABASE_URI")

        scheduler.init_app(app)

        # Register tasks with the scheduler
        from app.tasks.maintenance import (
            _get_expiry_check_interval,
            check_expiring,
            check_locked_out,
            notify_streaming_expirers,
            sync_moonbase_notices,
        )
        from app.tasks.update_check import fetch_and_cache_manifest

        # Add the expiry check task to the scheduler, passing the app instance
        scheduler.add_job(
            id="check_expiring",
            func=lambda: check_expiring(app),
            trigger="interval",
            minutes=_get_expiry_check_interval(),
            replace_existing=True,
        )

        # The mirror image of check_expiring: that one removes access when a
        # membership lapses, this one notices when a valid membership never got
        # its access back. Same cadence, because a paying customer locked out is
        # at least as urgent as a lapsed one still watching.
        scheduler.add_job(
            id="check_locked_out",
            func=lambda: check_locked_out(app),
            trigger="interval",
            minutes=_get_expiry_check_interval(),
            replace_existing=True,
        )

        # Notify expiring users who are actively streaming (on-screen message)
        scheduler.add_job(
            id="notify_streaming_expirers",
            func=lambda: notify_streaming_expirers(app),
            trigger="interval",
            minutes=_get_expiry_check_interval(),
            replace_existing=True,
        )

        # In-app expiry notice through Moonbase for members in their last day,
        # deleted again when they renew
        scheduler.add_job(
            id="sync_moonbase_notices",
            func=lambda: sync_moonbase_notices(app),
            trigger="interval",
            minutes=_get_expiry_check_interval(),
            replace_existing=True,
        )

        # Add the manifest fetch task to run every 24 hours
        scheduler.add_job(
            id="fetch_manifest",
            func=lambda: fetch_and_cache_manifest(app),
            trigger="interval",
            hours=24,
            replace_existing=True,
        )

        # Add the Stripe event sync (only if a key is configured). Registered
        # unconditionally when configured; the task itself re-checks the enabled
        # flag on every tick, so toggling it off in the UI takes effect without
        # a restart.
        # NOTE: init_extensions runs OUTSIDE an app context, so any DB read here
        # must push one explicitly. That is necessary and was never sufficient:
        # this block used to sit ABOVE db.init_app, where the context is there
        # and the engine is not, so the read raised every single boot. See the
        # comment on the ordering above.
        try:
            from app.services.scheduler_health import ensure_stripe_sync_job

            with app.app_context():
                # The scheduler is started a few lines below; registering a
                # pending job here keeps that order intact.
                ensure_stripe_sync_job(app, start_if_stopped=False)
        except Exception:
            # A missing settings table on a pre-migration boot is expected and
            # harmless — the settings screen registers the job when it saves.
            # Anything else is not, so this is an exception log, not a debug
            # line: the debug version is why a dead sync went unnoticed for two
            # days. ensure_stripe_sync_job already logs its own failures.
            app.logger.exception("Stripe sync job could not be registered at boot")

        # Add LDAP user sync task (only if LDAP is configured)
        from app.tasks.ldap_sync import _get_ldap_sync_interval, sync_ldap_users

        try:
            from app.models import LDAPConfiguration

            with app.app_context():
                ldap_enabled = (
                    LDAPConfiguration.query.filter_by(enabled=True).first() is not None
                )
            if ldap_enabled:
                scheduler.add_job(
                    id="sync_ldap_users",
                    func=lambda: sync_ldap_users(app),
                    trigger="interval",
                    minutes=_get_ldap_sync_interval(),
                    replace_existing=True,
                )
        except Exception:
            # Table may not exist yet if migrations haven't run
            app.logger.debug("LDAP sync job not registered (table may not exist yet)")

        # Note: WAL auto-checkpoints every 1000 pages (~4MB) automatically.
        # Manual checkpoint jobs can be added here if needed for large .db-wal files.

        # Start the scheduler - Flask-APScheduler handles Gunicorn coordination
        try:
            if not scheduler.running:
                scheduler.start()
                app.logger.info("APScheduler started successfully")
            else:
                app.logger.info("APScheduler already running")
        except Exception as e:
            # Error, not warning: if the scheduler does not start, EVERY
            # scheduled job stops — expiry checks, library scans and the Stripe
            # sync — while the app keeps serving requests as if nothing were
            # wrong. That combination is what hid a two-day outage of the
            # dispute feed. The /health watchdog retries from here.
            app.logger.error(f"Failed to start APScheduler: {e}", exc_info=True)

    # Always fetch manifest on startup after DB is initialized
    if not should_skip_scheduler:
        try:
            from app.tasks.update_check import fetch_and_cache_manifest

            fetch_and_cache_manifest(app)
        except Exception as e:
            app.logger.info("Initial manifest fetch failed: %s", e)


@login_manager.user_loader
def load_user(user_id):
    """Translate *user_id* from the session back into a user instance.

    Two cases are supported for backward-compatibility:

    1. ``"admin"`` – legacy constant representing the sole admin account
       backed by ``Settings`` rows.  We keep it around so existing sessions
       remain valid after upgrading.
    2. A decimal string – primary key of an ``AdminAccount`` row.
    """

    from .models import (  # imported lazily to avoid circular deps
        AdminAccount,
        AdminUser,
    )

    # ── legacy single-admin token ───────────────────────────────────────────
    if user_id == "admin":
        return AdminUser()

    # ── new multi-admin accounts ───────────────────────────────────────────
    if user_id.isdigit():
        return db.session.get(AdminAccount, int(user_id))

    return None


def _normalize_locale(code: str | None) -> str | None:
    """Normalise locale codes to the internal form, handling case and separators."""
    if not code:
        return None

    supported = current_app.config["LANGUAGES"]
    candidate = code.strip()
    if not candidate:
        return None

    candidate = candidate.replace("-", "_")
    lowered_map = {key.lower(): key for key in supported}

    if candidate.lower() in lowered_map:
        return lowered_map[candidate.lower()]

    base = candidate.split("_", 1)[0]
    return lowered_map.get(base.lower())


# Endpoints whose rendered page (and its form validation) is forced to es_MX.
# The invite landing + create-account form are all served by welcome-jellyfin.html
# through these three public endpoints.
# Every page a buyer sees between opening the invite link and finishing setup.
# All of it is force-rendered in Mexican Spanish; the admin side keeps the
# browser/session locale.
_SPANISH_GUEST_ENDPOINTS = frozenset(
    {
        "public.invite",
        "public.process_invitation",
        "public.join",
        # Reached only by a multi-server invite, which asks for one more password
        # before handing over to the wizard.
        "public.password_prompt",
        # The onboarding wizard. Without these the buyer went from a Spanish
        # invite page straight into an English wizard.
        #
        # Every one of these is somewhere a buyer actually lands: `start` is what
        # both join paths redirect to, `bundle_view` is where a bundled invite
        # goes instead, and `combo` serves multi-server invites.
        "wizard.start",
        "wizard.pre_wizard",
        "wizard.pre_wizard_complete",
        "wizard.post_wizard",
        "wizard.complete",
        "wizard.quick_connect",
        "wizard.bundle_view",
        "wizard.combo",
        # "Sincronizar": a member connecting another device from neexy.net.
        "public.sync_start",
        "public.sync_page",
        # The preview routes. They are how an admin actually checks a step, so
        # showing English there defeats the point of translating the step at all.
        #
        # The catch: preview renders any server type, and only the Jellyfin steps
        # are translated — the other six still have ~146 untranslated strings
        # between them. Previewing a Plex or Komga step therefore comes out part
        # Spanish, part English. That is deliberate: this fork runs Jellyfin
        # only, so those steps are never seen; translate them if that changes.
        "wizard.step",
        "wizard.bundle_preview",
    }
)


def _select_locale():
    supported_keys = current_app.config["LANGUAGES"].keys()
    forced = current_app.config.get("FORCE_LANGUAGE") or os.getenv("FORCE_LANGUAGE")
    if forced:
        normalised = _normalize_locale(forced)
        if normalised:
            return normalised
        current_app.logger.warning(
            "FORCE_LANGUAGE=%s ignored - unsupported locale", forced
        )

    if arg := request.args.get("lang"):
        normalised = _normalize_locale(arg)
        if normalised:
            session["lang"] = normalised
            return normalised

    # The public invite / create-account / wizard screens are served in Mexican
    # Spanish regardless of the visitor's browser language. Scoped to these
    # endpoints so the rest of the app keeps its normal (browser/admin) locale,
    # and applied without touching session["lang"] so it never leaks to later
    # pages.
    if request.endpoint in _SPANISH_GUEST_ENDPOINTS:
        forced_invite = _normalize_locale("es_MX")
        if forced_invite:
            return forced_invite

    if stored := session.get("lang"):
        if normalised := _normalize_locale(stored):
            if normalised != stored:
                session["lang"] = normalised
            return normalised
        session.pop("lang", None)

    if best := request.accept_languages.best_match(supported_keys):
        return best

    return current_app.config.get("BABEL_DEFAULT_LOCALE", "en")


def _configure_sqlite_for_concurrency(app):
    """Configure SQLite for optimal concurrent write performance.

    Enables WAL (Write-Ahead Logging) mode which allows:
    - Multiple readers can access the database simultaneously
    - Writers don't block readers
    - One writer can proceed while readers are active
    - Much better performance for concurrent workloads (4 workers + background threads)

    SAFETY: WAL mode requires local filesystem access. It will automatically
    fall back to DELETE journal mode if the filesystem doesn't support it.

    NOTE: WAL mode is automatically disabled during testing since tests run
    sequentially and don't benefit from concurrent access.
    """
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    @event.listens_for(Engine, "connect")
    def set_sqlite_pragma(dbapi_conn, _connection_record):
        """Set SQLite pragmas on each new connection."""
        # Only apply to SQLite databases - check the connection itself
        try:
            cursor = dbapi_conn.cursor()
            # Quick check if this is SQLite
            cursor.execute("SELECT sqlite_version()")
            cursor.fetchone()  # If this works, it's SQLite
        except Exception:
            # Not SQLite, skip configuration
            return

        # Skip WAL mode in testing - tests are sequential and don't need concurrency
        is_testing = app.config.get("TESTING", False)

        if is_testing:
            # Use DELETE mode for tests - simpler and no WAL file issues
            cursor.execute("PRAGMA journal_mode=DELETE")
            cursor.execute("PRAGMA synchronous=FULL")
            app.logger.info(
                "🧪 SQLite testing mode: DELETE journal, FK constraints enabled"
            )
        else:
            # Try to enable WAL mode - SQLite will refuse if filesystem doesn't support it
            result = cursor.execute("PRAGMA journal_mode=WAL").fetchone()
            journal_mode = result[0] if result else "unknown"

            if journal_mode.lower() != "wal":
                # WAL mode couldn't be enabled (likely network filesystem)
                app.logger.warning(
                    "⚠️  SQLite WAL mode not available (journal_mode=%s). "
                    "This may indicate a network filesystem (NFS/SMB) which can cause corruption. "
                    "For best results, use a local volume mount. "
                    "Falling back to safer DELETE mode with reduced concurrency.",
                    journal_mode,
                )
                # Ensure we're in DELETE mode for safety
                cursor.execute("PRAGMA journal_mode=DELETE")
                cursor.execute("PRAGMA synchronous=FULL")
            else:
                app.logger.info("✅ SQLite WAL mode enabled for concurrent writes")
                cursor.execute("PRAGMA synchronous=NORMAL")
                # Auto-checkpoint only applies to WAL mode
                cursor.execute("PRAGMA wal_autocheckpoint=1000")

        # Set busy timeout to 30 seconds (works with all journal modes)
        cursor.execute("PRAGMA busy_timeout=30000")
        # Enable foreign key constraints (CRITICAL - always enabled)
        cursor.execute("PRAGMA foreign_keys=ON")
        # Larger cache size for better performance (10MB)
        cursor.execute("PRAGMA cache_size=-10000")
        cursor.close()
