"""Flask-RESTX API routes with OpenAPI documentation."""

import datetime
import hashlib
import logging
import traceback
from functools import wraps
from typing import ClassVar

from flask import Blueprint, request
from flask_login import current_user
from flask_restx import Resource, abort
from sqlalchemy import func

from app.extensions import api, db, limiter, scaled_limit
from app.forms.validators import normalize_bound_email
from app.models import (
    AdminAccount,
    ApiKey,
    Invitation,
    Library,
    MediaServer,
    User,
    WebAuthnCredential,
)
from app.services.credentials import verify_media_credentials
from app.services.expiry import cleanup_expired_user_by_email
from app.services.invites import create_invite
from app.services.media.service import (
    delete_user,
    disable_user,
    enable_user,
    get_client_for_media_server,
    list_users_all_servers,
)
from app.services.server_name_resolver import get_display_name_info

from .models import (
    admin_list_model,
    api_key_list_model,
    error_model,
    invitation_create_request,
    invitation_create_response,
    invitation_list_model,
    library_list_model,
    server_list_model,
    status_model,
    success_message_model,
    user_extend_request,
    user_extend_response,
    user_list_model,
    user_max_sessions_request,
    user_max_sessions_response,
    user_password_reset_request,
    user_password_reset_response,
    user_update_expiry_request,
    user_update_expiry_response,
    user_username_reminder_request,
    user_username_reminder_response,
    user_verify_credentials_request,
    user_verify_credentials_response,
)

# Create the Blueprint for the API
api_bp = Blueprint("api", __name__, url_prefix="/api")

# Initialize Flask-RESTX with the blueprint
api.init_app(api_bp)

# Set up logging
logger = logging.getLogger("wizarr.api")

# Create namespaces for organizing endpoints
status_ns = api.namespace("status", description="System status operations")
users_ns = api.namespace("users", description="User management operations")
invitations_ns = api.namespace(
    "invitations", description="Invitation management operations"
)
libraries_ns = api.namespace("libraries", description="Library information operations")
servers_ns = api.namespace("servers", description="Server information operations")
api_keys_ns = api.namespace("api-keys", description="API key management operations")
admins_ns = api.namespace("admins", description="Admin management operations")


def require_api_key(f):
    """Decorator to require valid API key for endpoint access."""

    @wraps(f)
    def decorated_function(*args, **kwargs):
        auth_key = request.headers.get("X-API-Key")
        if not auth_key:
            logger.warning("API request without API key from %s", request.remote_addr)
            abort(401, error="Unauthorized")

        # Type assertion since we've already checked that auth_key exists
        assert isinstance(auth_key, str)

        # Hash the provided key to compare with stored hash
        key_hash = hashlib.sha256(auth_key.encode("utf-8")).hexdigest()
        api_key = ApiKey.query.filter_by(key_hash=key_hash, is_active=True).first()

        if not api_key:
            logger.warning(
                "API request with invalid API key from %s", request.remote_addr
            )
            abort(401, error="Unauthorized")

        # Update last used timestamp
        api_key.last_used_at = datetime.datetime.now(datetime.UTC)
        db.session.commit()

        logger.info(
            "API request authenticated with key '%s' from %s",
            api_key.name,
            request.remote_addr,
        )
        return f(*args, **kwargs)

    return decorated_function


def require_api_key_or_session(f):
    """Decorator to require either valid API key or authenticated session for endpoint access."""

    @wraps(f)
    def decorated_function(*args, **kwargs):
        # Check if user is authenticated via session (Flask-Login)
        if current_user.is_authenticated:
            logger.info(
                "API request authenticated via session from %s",
                request.remote_addr,
            )
            return f(*args, **kwargs)

        # Fall back to API key authentication
        auth_key = request.headers.get("X-API-Key")
        if not auth_key:
            logger.warning(
                "API request without API key or session from %s", request.remote_addr
            )
            abort(401, error="Unauthorized - API key or session required")

        # Type assertion since we've already checked that auth_key exists
        assert isinstance(auth_key, str)

        # Hash the provided key to compare with stored hash
        key_hash = hashlib.sha256(auth_key.encode("utf-8")).hexdigest()
        api_key = ApiKey.query.filter_by(key_hash=key_hash, is_active=True).first()

        if not api_key:
            logger.warning(
                "API request with invalid API key from %s", request.remote_addr
            )
            abort(401, error="Unauthorized")

        # Update last used timestamp
        api_key.last_used_at = datetime.datetime.now(datetime.UTC)
        db.session.commit()

        logger.info(
            "API request authenticated with key '%s' from %s",
            api_key.name,
            request.remote_addr,
        )
        return f(*args, **kwargs)

    return decorated_function


def _generate_invitation_url(code):
    """Generate the stable invitation path for the given code."""
    try:
        from flask import url_for

        return url_for("public.invite", code=code, _external=False)

    except Exception as e:
        logger.warning("Failed to generate invitation URL: %s", str(e))
        # Fallback to basic format
        return f"/j/{code}"


def _calculate_invitation_status(invitation):
    """Calculate the current status of an invitation based on its fields."""
    from datetime import UTC, datetime

    if invitation.used:
        return "used"

    # Check if invitation has expired
    if invitation.expires:
        # Handle timezone-aware/naive datetime comparison
        now = datetime.now(UTC)
        expires = invitation.expires

        # If expires is naive, assume it's UTC
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)

        if expires <= now:
            return "expired"

    # Otherwise it's pending
    return "pending"


@status_ns.route("")
class StatusResource(Resource):
    @api.doc("get_status", security="apikey")
    @api.marshal_with(status_model)
    @api.response(401, "Invalid or missing API key", error_model)
    @api.response(500, "Internal server error", error_model)
    @require_api_key
    def get(self):
        """Get overall statistics about your Wizarr instance."""
        try:
            logger.info("API: Getting system status")

            # Get statistics
            from datetime import UTC, datetime

            total_users = User.query.count()
            total_invitations = Invitation.query.count()

            # Calculate pending invitations: not used and (no expiry or not expired yet)
            now = datetime.now(UTC)

            # Get all unused invitations to check their status properly
            all_invitations = Invitation.query.filter(Invitation.used.is_(False)).all()
            pending_invitations = 0
            expired_invitations = 0

            for invitation in all_invitations:
                if invitation.expires is None:
                    pending_invitations += 1
                else:
                    expires = invitation.expires
                    # Handle timezone-naive datetime
                    if expires.tzinfo is None:
                        expires = expires.replace(tzinfo=UTC)

                    if expires > now:
                        pending_invitations += 1
                    else:
                        expired_invitations += 1

            return {
                "users": total_users,
                "invites": total_invitations,
                "pending": pending_invitations,
                "expired": expired_invitations,
            }
        except Exception as e:
            logger.error("Error getting system status: %s", str(e))
            logger.error(traceback.format_exc())
            return {"error": "Internal server error"}, 500


@admins_ns.route("")
class AdminListResource(Resource):
    @api.doc(
        "list_admins",
        security="apikey",
        params={
            "username": "Filter by username (exact match)",
        },
    )
    @api.marshal_with(admin_list_model)
    @api.response(401, "Invalid or missing API key", error_model)
    @api.response(500, "Internal server error", error_model)
    @require_api_key
    def get(self):
        """List all Wizarr admins. Supports filtering by username."""
        try:
            # Get query parameters
            username_filter = request.args.get("username")
            logger.info("API: Listing all admins (username=%s)", username_filter)

            # Optimized query: JOIN admins with passkey counts in single query
            query = (
                db.session.query(
                    AdminAccount.id,
                    AdminAccount.username,
                    AdminAccount.created_at,
                    func.count(WebAuthnCredential.id).label("passkey_count"),
                )
                .outerjoin(
                    WebAuthnCredential,
                    AdminAccount.id == WebAuthnCredential.admin_account_id,
                )
                .group_by(
                    AdminAccount.id, AdminAccount.username, AdminAccount.created_at
                )
                .order_by(AdminAccount.username)
            )

            # Apply username filter at database level if specified
            if username_filter:
                query = query.filter(AdminAccount.username == username_filter)

            results = query.all()

            # Format response
            admins_list = [
                {
                    "id": result.id,
                    "username": result.username,
                    "passkeys": result.passkey_count,
                    "created": result.created_at.isoformat()
                    if result.created_at
                    else None,
                }
                for result in results
            ]

            return {"admins": admins_list, "count": len(admins_list)}

        except Exception as e:
            logger.error("Error listing admins: %s", str(e))
            logger.error(traceback.format_exc())
            return {"error": "Internal server error"}, 500


@users_ns.route("")
class UsersListResource(Resource):
    @api.doc(
        "list_users",
        security="apikey",
        params={
            "username": "Filter by username (exact match)",
            "email": "Filter by email address (exact match)",
        },
    )
    @api.marshal_with(user_list_model)
    @api.response(401, "Invalid or missing API key", error_model)
    @api.response(500, "Internal server error", error_model)
    @require_api_key
    def get(self):
        """List all users across all media servers. Supports filtering by username or email."""
        try:
            # Get query parameters
            username_filter = request.args.get("username")
            email_filter = request.args.get("email")

            logger.info(
                "API: Listing all users (username=%s, email=%s)",
                username_filter,
                email_filter,
            )
            users_by_server = list_users_all_servers()

            # Format response
            users_list = []
            for server_id, users in users_by_server.items():
                # Get server info
                server = db.session.get(MediaServer, server_id)
                if not server:
                    continue

                for user in users:
                    # Apply filters if specified
                    if username_filter and user.username != username_filter:
                        continue
                    if email_filter and user.email != email_filter:
                        continue

                    users_list.append(
                        {
                            "id": user.id,
                            "username": user.username,
                            "email": user.email,
                            "server": server.name,
                            "server_type": server.server_type,
                            "expires": user.expires.isoformat()
                            if user.expires
                            else None,
                            "created_at": user.created_at.isoformat()
                            if hasattr(user, "created_at") and user.created_at
                            else None,
                        }
                    )

            return {"users": users_list, "count": len(users_list)}

        except Exception as e:
            logger.error("Error listing users: %s", str(e))
            logger.error(traceback.format_exc())
            return {"error": "Internal server error"}, 500


@users_ns.route("/<int:user_id>")
class UserResource(Resource):
    @api.doc("delete_user", security="apikey")
    @api.response(200, "User deleted successfully", success_message_model)
    @api.response(401, "Invalid or missing API key", error_model)
    @api.response(404, "User not found", error_model)
    @api.response(500, "Internal server error", error_model)
    @require_api_key
    def delete(self, user_id):
        """Delete a specific user by ID."""
        # Find user first, outside try block
        user = db.session.get(User, user_id)
        if not user:
            abort(404, error="User not found")
            return None  # Type narrowing: unreachable but helps type checker

        # Get server info for the user
        server = db.session.get(MediaServer, user.server_id)
        if not server:
            abort(404, error="Server not found for user")

        try:
            logger.info("API: Deleting user %s", user_id)

            # Delete user using the service (takes only user.id)
            delete_user(user.id)
            return {"message": f"User {user.username} deleted successfully"}

        except Exception as e:
            logger.error("Error deleting user %s: %s", user_id, str(e))
            logger.error(traceback.format_exc())
            return {"error": "Internal server error"}, 500


@users_ns.route("/<int:user_id>/enable")
class UserEnableResource(Resource):
    @api.doc("enable_user", security="apikey")
    @api.response(200, "User enabled successfully", success_message_model)
    @api.response(401, "Invalid or missing API key", error_model)
    @api.response(404, "User not found", error_model)
    @api.response(502, "Media server refused or does not support enabling", error_model)
    @api.response(500, "Internal server error", error_model)
    @require_api_key
    def post(self, user_id):
        """Enable a specific user by ID.

        This will enable the user account on the media server if the server supports it.

        Returns 502 when the media server refuses or does not support enabling.
        This used to answer 200 with a "Enable failed..." message, which made
        success and failure indistinguishable to an API client — a paid renewal
        would report as delivered while the account stayed disabled.
        """
        # Find user first, outside try block
        user = db.session.get(User, user_id)
        if not user:
            abort(404, error="User not found")
            return None  # Type narrowing: unreachable but helps type checker

        # Get server info for the user
        server = db.session.get(MediaServer, user.server_id)
        if not server:
            abort(404, error="Server not found for user")

        try:
            logger.info("API: Attempting to enable user %s", user_id)

            # Try to enable user
            result = enable_user(user.id)

            if not result:
                logger.warning(
                    "Enable failed or not supported for user %s",
                    user_id,
                )
                return {
                    "error": f"Enable failed or not supported for user {user.username}"
                }, 502

            # The account is live again, so the expiry sweep's record of it is
            # stale — without this the admin UI keeps listing a renewed customer
            # under "expired users". Mirrors cleanup_expired_user_by_email's
            # existing use on re-signup.
            if user.email:
                cleanup_expired_user_by_email(user.email)

            return {"message": f"User {user.username} enabled successfully"}

        except Exception as e:
            logger.error("Error enabling user %s: %s", user_id, str(e))
            logger.error(traceback.format_exc())
            return {"error": "Internal server error"}, 500


@users_ns.route("/<int:user_id>/disable")
class UserDisableResource(Resource):
    @api.doc("disable_user", security="apikey")
    @api.response(200, "User disabled successfully", success_message_model)
    @api.response(401, "Invalid or missing API key", error_model)
    @api.response(404, "User not found", error_model)
    @api.response(500, "Internal server error", error_model)
    @require_api_key
    def post(self, user_id):
        """Disable a specific user by ID.

        Never falls back to deleting. A failed disable returns 502 so the caller
        can retry or alert: deletion is irreversible, and a caller that asked to
        DISABLE an account has not consented to losing it.
        """
        # Find user first, outside try block
        user = db.session.get(User, user_id)
        if not user:
            abort(404, error="User not found")
            return None  # Type narrowing: unreachable but helps type checker

        # Get server info for the user
        server = db.session.get(MediaServer, user.server_id)
        if not server:
            abort(404, error="Server not found for user")

        try:
            logger.info("API: Attempting to disable user %s", user_id)

            # Try to disable user
            result = disable_user(user.id)

            if result:
                return {"message": f"User {user.username} disabled successfully"}

            # Do NOT delete. The caller asked to disable; escalating to an
            # irreversible delete on failure is how paying customers lose their
            # accounts. Report the failure and let the caller decide.
            logger.error(
                "Disable failed for user %s on %s - refusing to delete instead",
                user_id,
                server.server_type,
            )
            return {
                "error": f"Could not disable user {user.username} on {server.server_type}"
            }, 502

        except Exception as e:
            logger.error("Error disabling user %s: %s", user_id, str(e))
            logger.error(traceback.format_exc())
            return {"error": "Internal server error"}, 500


@users_ns.route("/<int:user_id>/renewal-screen")
class UserRenewalScreenResource(Resource):
    @api.doc("move_user_to_renewal_screen", security="apikey")
    @api.response(200, "Moved, or already there")
    @api.response(401, "Invalid or missing API key", error_model)
    @api.response(404, "User not found", error_model)
    @api.response(409, "Not a lapsed Jellyfin membership in restrict mode", error_model)
    @api.response(502, "Jellyfin refused the restriction", error_model)
    @require_api_key
    def post(self, user_id):
        """Move one lapsed account to the renewal screen, lifting IsDisabled.

        The expiry run only moves accounts it can prove the expiry sweep
        disabled for their current expiry, so a ban made in Jellyfin never
        gets its sign-in back. Anything else stays disabled — and answers 403 —
        until an operator calls this. `diagnosis` says why the automatic pass
        left it alone.
        """
        from app.services.expiry import move_to_renewal_screen

        user = db.session.get(User, user_id)
        if not user:
            abort(404, error="User not found")
            return None

        outcome, diagnosis = move_to_renewal_screen(user)
        if outcome == "not_applicable":
            return {
                "error": (
                    "Only a lapsed Jellyfin membership can go to the renewal "
                    "screen, and only with Expiry Action set to restrict."
                ),
                "diagnosis": diagnosis,
            }, 409
        if outcome == "failed":
            return {
                "error": f"Jellyfin refused to restrict {user.username}. Safe to retry.",
                "diagnosis": diagnosis,
            }, 502
        return {"moved": outcome == "moved", "diagnosis": diagnosis}


def _accepted(response) -> bool:
    """Limiter ``deduct_when``: charge only requests that were accepted."""
    return response.status_code == 200


def _sync_handoff_rate_key() -> str:
    """Per-account bucket: every call comes from the storefront's few IPs, so
    the default per-IP key would be one bucket shared by every member."""
    return f"synchandoff:{(request.view_args or {}).get('user_id')}"


@users_ns.route("/<int:user_id>/sync-handoff")
class UserSyncHandoffResource(Resource):
    """Mint a one-time link into Quick Connect for an ACTIVE member.

    The storefront calls this right after verify-credentials accepted the
    member's password, and sends the browser to ``path``. It is the only
    place "Sincronizar" checks that the membership is active —
    verify-credentials answers valid=true for a lapsed account on purpose,
    because renewal needs that.
    """

    # Class-level for the reason given on UserVerifyCredentialsResource.
    # `deduct_when`: the limiter runs BEFORE @require_api_key, and user ids are
    # small sequential integers, so without it keyless requests could spend
    # every member's allowance and lock them all out of Sincronizar.
    decorators: ClassVar[list] = [
        limiter.limit(
            scaled_limit("20 per hour"),
            key_func=_sync_handoff_rate_key,
            deduct_when=_accepted,
        ),
    ]

    @api.doc("create_sync_handoff", security="apikey")
    @api.response(200, "Handoff minted: {path, expires_in}")
    @api.response(401, "Invalid or missing API key", error_model)
    @api.response(404, "User not found", error_model)
    @api.response(
        409, "Membership inactive or server without Quick Connect", error_model
    )
    @require_api_key
    def post(self, user_id):
        """Create a single-use /sync link for one member."""
        from app.services.sync_handoff import (
            HANDOFF_TTL_SECONDS,
            create_handoff,
            is_membership_active,
            supports_quick_connect,
        )

        user = db.session.get(User, user_id)
        if not user:
            abort(404, error="User not found")
            return None

        if not supports_quick_connect(user):
            return {"error": "Not a Jellyfin account", "reason": "unsupported"}, 409
        if not is_membership_active(user):
            return {"error": "Membership is not active", "reason": "inactive"}, 409

        token = create_handoff(user)
        return {"path": f"/sync/{token}", "expires_in": HANDOFF_TTL_SECONDS}


@users_ns.route("/<int:user_id>/extend")
class UserExtendResource(Resource):
    @api.doc("extend_user_expiry", security="apikey")
    @api.expect(user_extend_request)
    @api.marshal_with(user_extend_response)
    @api.response(401, "Invalid or missing API key", error_model)
    @api.response(404, "User not found", error_model)
    @api.response(502, "Media server refused to reactivate the account", error_model)
    @api.response(500, "Internal server error", error_model)
    @require_api_key
    def post(self, user_id):
        """Extend a user's expiry date, reactivating the account if needed.

        This is the whole renewal in one call. A disabled account — which is
        what an expired one looks like — is turned back on before the date
        moves, so a caller does NOT need to follow this with POST /enable.

        Returns 502 when the account could not be reactivated. The expiry is
        left UNCHANGED in that case, which makes the call safe to retry: `days`
        is added to the existing date, so a partial success followed by a retry
        would otherwise grant the time twice.

        `reactivated` in the response says whether this renewal actually turned
        an account back on, as opposed to extending one that was still active.
        """
        # Find user first, outside try block to allow abort to work properly
        user = db.session.get(User, user_id)
        if not user:
            abort(404, error="User not found")
            return None  # Type narrowing: unreachable but helps type checker

        # A renewal is ONE operation from the buyer's side: they paid for
        # access, so moving the date while the account stays disabled delivers a
        # renewal that does not work. Reactivating here is what makes this
        # endpoint sufficient on its own; callers no longer have to remember to
        # follow it with POST /enable.
        #
        # Order matters twice over:
        #
        # 1. The enable runs BEFORE the date moves because extending is not
        #    idempotent — `days` is added to what is already there — so a caller
        #    retrying after a failure would stack a second `days` on top.
        #    Failing before the write leaves nothing to undo.
        #
        # 2. It sits OUTSIDE the try block below for the same reason the 404
        #    above does: `abort` raises an HTTPException, and that block's broad
        #    `except Exception` would swallow the 502 into a 500 whose body
        #    marshals to {"message": null, ...} — a failed renewal that reads
        #    like a delivered one, which is the exact bug POST /enable's 502 was
        #    introduced to kill.
        #
        # `user.is_disabled` rather than a live read of the media server's
        # policy: sauron's own column is the source of truth here, the same
        # choice app/services/credentials.py makes and for the same reason.
        # `restricted_policy` too: an account on the renewal screen must come
        # back even if something cleared the flag, or the member pays and keeps
        # looking at "Membresía vencida".
        reactivated = False
        if user.is_disabled or user.restricted_policy is not None:
            try:
                enabled = enable_user(user.id)
            except Exception as exc:
                logger.error(
                    "Renewal reactivation raised for user %s: %s", user_id, exc
                )
                enabled = False

            if not enabled:
                logger.warning(
                    "Renewal for user %s could not reactivate the account", user_id
                )
                abort(
                    502,
                    error=(
                        f"Expiry NOT extended: could not reactivate "
                        f"{user.username} on the media server. Safe to retry."
                    ),
                )
            reactivated = True

            # The account is live again, so the expiry sweep's record of it is
            # stale. Mirrors the same cleanup in POST /enable.
            if user.email:
                cleanup_expired_user_by_email(user.email)

        try:
            logger.info("API: Extending expiry for user %s", user_id)

            # Get request data
            data = api.payload or {}
            days = data.get("days", 30)

            # Extend from the LATER of now and the current expiry.
            #
            # Adding to a past date was the bug this replaces: an account that
            # lapsed 60 days ago, renewed for 30, landed 30 days BEFORE today,
            # and the next expiry sweep disabled the buyer again minutes after
            # they paid. Taking the maximum still credits unused time to
            # somebody renewing early, which is the behaviour worth keeping.
            now = datetime.datetime.now(datetime.UTC)
            base = now
            if user.expires:
                current = user.expires
                if current.tzinfo is None:
                    current = current.replace(tzinfo=datetime.UTC)
                base = max(now, current)

            new_expiry = base + datetime.timedelta(days=days)

            user.expires = new_expiry
            db.session.commit()

            # This endpoint is how a paid renewal reaches sauron, so it is the
            # only place that knows a membership was renewed. Stripe cannot
            # tell us: renewals here are one-off charges, not subscriptions.
            # After the commit, and best-effort — a notification agent that is
            # down must not turn a renewal the buyer paid for into a 500.
            try:
                from app.local_time import format_local
                from app.services.notifications import notify

                notify(
                    "Membership renewed",
                    f"{user.username} renewed for {days} more days "
                    f"(now expires {format_local(new_expiry)})"
                    + (" and was reactivated." if reactivated else "."),
                    tags="tada",
                    event_type="user_renewed",
                )
            except Exception as exc:
                logger.warning("Failed to send renewal notification: %s", exc)

            # A member who renewed must stop seeing "vence dentro de 1 día".
            # Never raises; the scheduled sync retries a removal that fails.
            from app.services.moonbase_expiry_notify import retract_notice_if_renewed

            retract_notice_if_renewed(user)

            return {
                "message": f"User {user.username} expiry extended by {days} days",
                "new_expiry": new_expiry.isoformat(),
                "reactivated": reactivated,
            }

        except Exception as e:
            logger.error("Error extending user %s expiry: %s", user_id, str(e))
            logger.error(traceback.format_exc())
            return {"error": "Internal server error"}, 500


@users_ns.route("/<int:user_id>/update-expiry")
class UserUpdateExpiryResource(Resource):
    @api.doc("update_user_expiry", security="apikey")
    @api.expect(user_update_expiry_request)
    @api.marshal_with(user_update_expiry_response)
    @api.response(401, "Invalid or missing API key", error_model)
    @api.response(404, "User not found", error_model)
    @api.response(500, "Internal server error", error_model)
    @require_api_key
    def put(self, user_id):
        """Update a user's expiry date to a specific date or unlimited.

        Deliberately does NOT reactivate a disabled account, unlike
        POST /extend. This endpoint sets an arbitrary date, and setting one in
        the PAST is how an operator schedules an expiry — turning the account
        back on here would defeat that. `/extend` is the renewal path; this one
        is administrative.

        The gap that leaves — a future date on a disabled account — is caught by
        app/services/renewal_health.py rather than papered over here.
        """
        # Find user first, outside try block to allow abort to work properly
        user = db.session.get(User, user_id)
        if not user:
            abort(404, error="User not found")
            return None  # Type narrowing: unreachable but helps type checker

        try:
            logger.info("API: Updating expiry for user %s", user_id)

            # Get request data
            data = api.payload or {}
            new_expiry = data.get("expires")

            # Parse the datetime if provided
            if new_expiry is not None and isinstance(new_expiry, str):
                try:
                    # Parse ISO format datetime string
                    new_expiry = datetime.datetime.fromisoformat(
                        new_expiry.replace("Z", "+00:00")
                    )
                    # Ensure it's UTC timezone aware
                    if new_expiry.tzinfo is None:
                        new_expiry = new_expiry.replace(tzinfo=datetime.UTC)
                except ValueError as e:
                    return {
                        "error": f"Invalid datetime format. Expected ISO format: {e!s}"
                    }, 400

            # Update the user's expiry
            user.expires = new_expiry
            db.session.commit()

            # A later date is a renewal too, so the Moonbase expiry notice goes.
            # Never raises; the scheduled sync retries a removal that fails.
            from app.services.moonbase_expiry_notify import retract_notice_if_renewed

            retract_notice_if_renewed(user)

            # Prepare response message
            if new_expiry is None:
                message = f"User {user.username} expiry updated to unlimited"
                response_expiry = None
            else:
                message = (
                    f"User {user.username} expiry updated to {new_expiry.isoformat()}"
                )
                response_expiry = new_expiry.isoformat()

            return {
                "message": message,
                "new_expiry": response_expiry,
            }

        except Exception as e:
            logger.error("Error updating user %s expiry: %s", user_id, str(e))
            logger.error(traceback.format_exc())
            return {"error": "Internal server error"}, 500


# Attempts per username per hour on verify-credentials. 7 since 2026.11.2: 3
# left a customer retyping a password stuck for an hour. Safe only while every
# account has LoginAttemptsBeforeLockout = -1 (sauron writes it at signup;
# measured on all 16 accounts on 2026-11-05). Each attempt is a real Jellyfin
# login, so a positive lockout below this number would let the public renewal
# form disable an account. The storefront's own per-username cap must not exceed
# this one (neexy lib/renewal.ts).
VERIFY_CREDENTIALS_PER_USERNAME_PER_HOUR = "7 per hour"


def _verify_credentials_rate_key() -> str:
    """Rate-limit key for the credential check: the submitted username.

    Normalised so "Juan", "juan" and " juan " share one allowance instead of
    handing an attacker three. Namespaced so it can never collide with the
    per-IP bucket on the same endpoint.

    Applies to whatever string was submitted, existing account or not — the
    limiter must not become the enumeration oracle the endpoint itself avoids.
    """
    payload = request.get_json(silent=True) or {}
    username = payload.get("username")
    if not isinstance(username, str):
        return "verifycreds:__malformed__"
    return f"verifycreds:{username.strip().lower()[:64]}"


@users_ns.route("/verify-credentials")
class UserVerifyCredentialsResource(Resource):
    """Prove ownership of a media account with its own username + password.

    Built for self-service renewal checkouts: before taking money to renew
    account X, the payment flow has to know the buyer actually owns X.

    ── Enumeration ──────────────────────────────────────────────────────────
    ALWAYS answers 200 with the same body shape. Unknown username, wrong
    password, disabled account and unsupported server type are indistinguishable
    from outside. Do not "improve" the error reporting here: Jellyfin itself
    leaks this distinction (401 vs 403) and collapsing it is the point.

    ── Account lockout ──────────────────────────────────────────────────────
    Jellyfin disables an account after LoginAttemptsBeforeLockout failed logins,
    so an uncapped public form here would let anyone disable a paying customer's
    account. Two mitigations, and the second is the one that actually holds:

      1. The caps below. They bound the rate, but NOT the total: Jellyfin's
         InvalidLoginAttemptCount persists and only resets on a SUCCESSFUL
         login, so failures accumulate across windows.
      2. app/services/credentials.py detects a lockout it caused and re-enables
         the account. A successful check also resets Jellyfin's counter to zero,
         which is what actually heals an account that has been probed.
    """

    # Class-level rather than per-method: this is the shape flask-restx supports
    # for Flask-Limiter. A @limiter.limit stacked directly on `post` registers
    # against the METHOD's qualname, while at request time Flask-Limiter resolves
    # limits through the endpoint's view function — which for a Resource is the
    # dispatcher, not the method — so the decorated limit is never found and the
    # endpoint silently runs uncapped. Safe here because `post` is the only
    # method on this Resource.
    decorators: ClassVar[list] = [
        limiter.limit(scaled_limit("20 per hour")),
        limiter.limit(
            scaled_limit(VERIFY_CREDENTIALS_PER_USERNAME_PER_HOUR),
            key_func=_verify_credentials_rate_key,
        ),
        limiter.limit(
            scaled_limit("10 per day"), key_func=_verify_credentials_rate_key
        ),
    ]

    @api.doc("verify_user_credentials", security="apikey")
    @api.expect(user_verify_credentials_request)
    @api.response(
        200, "Check completed (see `valid`)", user_verify_credentials_response
    )
    @api.response(400, "Malformed request body", error_model)
    @api.response(401, "Invalid or missing API key", error_model)
    @api.response(429, "Too many attempts", error_model)
    @require_api_key
    def post(self):
        """Verify a media account's username and password."""
        data = api.payload or {}
        username = data.get("username")
        password = data.get("password")

        # Shape check only. A missing field is a caller bug, not a failed login,
        # so it is safe to report — it says nothing about any account.
        if not isinstance(username, str) or not isinstance(password, str):
            return {"error": "username and password are required strings"}, 400

        try:
            # The password is passed straight through as a local and never
            # logged, echoed, or persisted anywhere in this call.
            user_id = verify_media_credentials(username, password)
        except Exception as e:
            # Log the failure WITHOUT the payload, then answer exactly like a
            # rejected password: an internal error must not become a signal
            # that distinguishes one account from another.
            logger.error("Error verifying credentials: %s", str(e))
            logger.error(traceback.format_exc())
            return {"valid": False, "user_id": None}

        if user_id is None:
            logger.info("API: credential check rejected")
            return {"valid": False, "user_id": None}

        logger.info("API: credential check passed for user %s", user_id)
        return {"valid": True, "user_id": user_id}


def _password_reset_rate_key() -> str:
    """Rate-limit key for the reset request: the submitted username.

    Same normalisation and namespacing as _verify_credentials_rate_key, and for
    the same reason — the limiter must not answer a question the endpoint
    refuses to answer.
    """
    payload = request.get_json(silent=True) or {}
    username = payload.get("username")
    if not isinstance(username, str):
        return "pwreset:__malformed__"
    return f"pwreset:{username.strip().lower()[:64]}"


@users_ns.route("/password-reset-request")
class UserPasswordResetRequestResource(Resource):
    """Mail a password reset link to the owner of a media account.

    Built for the public "olvidé mi contraseña" form on the storefront, which
    knows a username and nothing else. Everything the link needs — minting the
    token, building the URL, delivering it, logging the send — already lives in
    ``send_password_reset_email``; this is the door that lets an outside caller
    reach it.

    ── Enumeration ──────────────────────────────────────────────────────────
    ALWAYS answers ``200 {"accepted": true}``. Unknown username, account with
    no email on file, Resend switched off, Resend rejecting the send, several
    accounts sharing one username — all identical from outside. The caller
    CANNOT tell whether an email went out, and that is deliberate: this form is
    public and unauthenticated from the buyer's side, so any difference in the
    reply is a free "does this account exist?" oracle. The real outcome goes to
    the log and to Activity > Resend, which is where an operator can act on it.

    The one exception is a malformed body (missing/non-string username), which
    is a 400. That is a caller bug and says nothing about any account.

    ── Timing ───────────────────────────────────────────────────────────────
    The BODY is uniform but the clock is not: a hit does a DB write plus a
    round trip to Resend, a miss returns after one SELECT. Closing that gap is
    the caller's job — neexy holds every response to a fixed floor before
    answering the browser. What bounds it here is the per-IP cap below, since
    separating those two distributions takes many samples.

    ── Reset links are single-use and mutually exclusive ─────────────────────
    ``create_reset_token`` marks every older unused token for the user as used,
    so a request made while a real one is in flight invalidates the link the
    owner is holding. It cannot be READ by whoever triggered it — delivery only
    ever goes to the address on file — so the worst case is the owner needing
    to ask again. The caps are what keep that from being a usable nuisance.
    """

    # Class-level for the same flask-restx reason spelled out in
    # UserVerifyCredentialsResource: a @limiter.limit stacked on `post` is
    # registered against the method and never resolved at request time, so the
    # endpoint would run uncapped. `post` is the only method here.
    #
    # The per-username caps are the real anti-abuse control, and the only ones
    # that isolate one person from another: they key on the username in the
    # BODY. They mirror verify-credentials.
    #
    # The unkeyed caps are a QUOTA guard, not a per-caller one, and must not be
    # read as "10 attempts per visitor". The default key_func is
    # get_remote_address, and the caller here is a storefront making a
    # server-to-server request, so every buyer on the internet arrives from the
    # same handful of egress addresses. Sized to the Resend free tier instead —
    # 100/day is literally the quota, and the hourly ceiling stops one burst
    # from eating the whole day's allowance before anyone notices.
    #
    # Per-BUYER IP limiting has to happen in the storefront, which is the only
    # place that can see the buyer's address.
    #
    # `deduct_when`: only an ACCEPTED request (200) spends allowance. These
    # decorators wrap the whole resource, so they run before require_api_key
    # and the body check; without it, anyone who can reach this host could
    # burn the 30/hour with key-less junk and switch resets off for everyone
    # (found reviewing username-reminder-request, 2026-09-30).
    decorators: ClassVar[list] = [
        limiter.limit(scaled_limit("100 per day"), deduct_when=_accepted),
        limiter.limit(scaled_limit("30 per hour"), deduct_when=_accepted),
        limiter.limit(
            scaled_limit("3 per hour"),
            key_func=_password_reset_rate_key,
            deduct_when=_accepted,
        ),
        limiter.limit(
            scaled_limit("10 per day"),
            key_func=_password_reset_rate_key,
            deduct_when=_accepted,
        ),
    ]

    @api.doc("request_password_reset", security="apikey")
    @api.expect(user_password_reset_request)
    @api.response(200, "Request accepted", user_password_reset_response)
    @api.response(400, "Malformed request body", error_model)
    @api.response(401, "Invalid or missing API key", error_model)
    @api.response(429, "Too many attempts", error_model)
    @require_api_key
    def post(self):
        """Email a password reset link to a media account's owner."""
        from app.services.resend_email import send_password_reset_email

        data = api.payload or {}
        username = data.get("username")

        # Shape check only — a caller bug, not a failed lookup, so it is safe
        # to report. Everything past this point answers identically.
        if not isinstance(username, str) or not username.strip():
            return {"error": "username is required and must be a non-empty string"}, 400

        accepted = {"accepted": True}
        wanted = username.strip().lower()

        try:
            # Trim in SQL as well as in Python: usernames imported from a media
            # server have been seen with surrounding whitespace, and a row that
            # only differs by that must still be found.
            matches = (
                User.query.filter(func.lower(func.trim(User.username)) == wanted)
                .order_by(User.id)
                .all()
            )
        except Exception as e:
            # Exception NAME only: a SQLAlchemy error's text includes the bound
            # parameters — the typed username, existing or not — and so would
            # its traceback. That is the probe list this endpoint withholds.
            logger.error(
                "Error looking up username for password reset: %s", type(e).__name__
            )
            return accepted

        if not matches:
            # No username in the message. A log of attempted names is the probe
            # list this endpoint exists to withhold, and it would include the
            # ones that do not exist.
            logger.info("API: password reset requested for an unknown username")
            return accepted

        if len(matches) > 1:
            # One row per media server, so a person on two servers yields two.
            # A reset token belongs to ONE row and changes the password on that
            # server alone, so picking arbitrarily would reset an account the
            # requester may not have meant and leave the other untouched.
            # Refusing is the safe half of that choice; the operator gets the
            # ids and can send a link by hand from the admin modal.
            logger.warning(
                "API: password reset refused, %s accounts share a username: ids=%s",
                len(matches),
                [u.id for u in matches],
            )
            return accepted

        user = matches[0]

        try:
            result = send_password_reset_email(user)
        except Exception as e:
            # send_password_reset_email contracts never to raise. Belt and
            # braces: a 500 here would be the one response that stands out.
            # Name only, as in the lookup above.
            logger.error("Error sending password reset email: %s", type(e).__name__)
            return accepted

        if result.ok:
            logger.info("API: password reset email sent for user %s", user.id)
        else:
            # The operator's only signal for "no_email" in particular, which
            # never reaches Activity > Resend: send_password_reset_email
            # returns before send_email, so no resend_email row is written.
            # Code and id only: the message names the account, and Resend's can
            # echo the recipient. The id is enough to open the user.
            logger.warning(
                "API: password reset email NOT sent for user %s: code=%s",
                user.id,
                result.error_code,
            )

        return accepted


def _username_reminder_rate_key() -> str:
    """Rate-limit key for the username reminder: the submitted email.

    Normalised exactly like the lookup (trim + lowercase), so case variants of
    one address share one allowance instead of each getting their own.
    """
    payload = request.get_json(silent=True) or {}
    email = payload.get("email")
    if not isinstance(email, str):
        return "userreminder:__malformed__"
    return f"userreminder:{email.strip().lower()[:254]}"


@users_ns.route("/username-reminder-request")
class UserUsernameReminderRequestResource(Resource):
    """Mail someone the usernames registered with their email address.

    The public "olvidé mi usuario" form on the storefront, and the mirror of
    password-reset-request: that one starts from a username and mails a link,
    this one starts from an address and mails the names. Read the two together
    — every rule below has the same reason there.

    ── Enumeration ──────────────────────────────────────────────────────────
    ALWAYS answers ``200 {"accepted": true}`` for a well-formed address:
    unknown address, Resend off, Resend rejecting the send — all identical. An
    address is MORE sensitive to enumerate than a username (it is personal data
    and reusable elsewhere), so "does this address have an account here?" must
    stay unanswerable. The real outcome goes to the log and Activity > Resend.

    A malformed body — missing, not a string, not shaped like an address — is a
    400. The storefront validates before calling, so that is a caller bug, and
    the shape of a string says nothing about any account.

    ── Who receives it ───────────────────────────────────────────────────────
    Only ever the address ON FILE, never the one typed. They match
    case-insensitively, so this is the same mailbox, but sending to the stored
    spelling means nothing a visitor types is ever used as a recipient.

    Several matches are all listed, unlike the reset endpoint which refuses an
    ambiguous username. The reset has to pick ONE account to change; this
    changes nothing, and every name listed already belongs to the recipient.

    ── Timing ───────────────────────────────────────────────────────────────
    Same as the reset: a hit costs a round trip to Resend, a miss one SELECT.
    The storefront holds every answer to a fixed floor.
    """

    # Class-level for the flask-restx reason in UserVerifyCredentialsResource.
    #
    # Per-address caps are the anti-abuse control: they stop one inbox from
    # being flooded. The unkeyed caps are a quota guard, as on the reset — and
    # deliberately LOWER than the reset's, because the two draw on the same
    # Resend allowance (100/day on the free tier) and a forgotten username is
    # the rarer case. Together they can never spend more than the reset alone
    # could before this existed plus 30.
    #
    # `deduct_when`: only an ACCEPTED request (200) spends allowance. These
    # decorators wrap the whole resource, so they run before require_api_key
    # and before the body check — without it, anyone who can reach this host
    # could burn the global 10/hour with key-less junk and quietly switch the
    # feature off for everyone (security review, 2026-09-29).
    decorators: ClassVar[list] = [
        limiter.limit(scaled_limit("30 per day"), deduct_when=_accepted),
        limiter.limit(scaled_limit("10 per hour"), deduct_when=_accepted),
        limiter.limit(
            scaled_limit("3 per hour"),
            key_func=_username_reminder_rate_key,
            deduct_when=_accepted,
        ),
        limiter.limit(
            scaled_limit("10 per day"),
            key_func=_username_reminder_rate_key,
            deduct_when=_accepted,
        ),
    ]

    @api.doc("request_username_reminder", security="apikey")
    @api.expect(user_username_reminder_request)
    @api.response(200, "Request accepted", user_username_reminder_response)
    @api.response(400, "Malformed request body", error_model)
    @api.response(401, "Invalid or missing API key", error_model)
    @api.response(429, "Too many attempts", error_model)
    @require_api_key
    def post(self):
        """Email the usernames registered with an address to that address."""
        from app.services.resend_email import send_username_reminder_email

        data = api.payload or {}
        try:
            wanted = normalize_bound_email(data.get("email"))
        except ValueError:
            return {"error": "email is required and must be a valid address"}, 400

        accepted = {"accepted": True}

        try:
            # Trimmed in SQL too: addresses imported from a media server have
            # been seen with surrounding whitespace, same as usernames.
            matches = (
                User.query.filter(func.lower(func.trim(User.email)) == wanted)
                .order_by(User.id)
                .all()
            )
        except Exception as e:
            # Exception NAME only: a SQLAlchemy error's text includes the bound
            # parameters — the typed address — and so would its traceback.
            logger.error(
                "Error looking up email for username reminder: %s", type(e).__name__
            )
            return accepted

        if not matches:
            # No address in the message, for the reason the reset keeps names
            # out of its log: it would be a list of probes, misses included.
            logger.info("API: username reminder requested for an unknown email")
            return accepted

        # One entry per distinct name. The same person on two servers shows up
        # as two rows with one username, and listing it twice reads like a bug.
        usernames: list[str] = []
        seen: set[str] = set()
        for user in matches:
            name = (user.username or "").strip()
            if name and name.lower() not in seen:
                seen.add(name.lower())
                usernames.append(name)

        first = matches[0]

        try:
            result = send_username_reminder_email(
                first.email.strip(), usernames, user_id=first.id
            )
        except Exception as e:
            # The sender contracts never to raise; a 500 here would be the one
            # response that stands out. Name only, as in the lookup above.
            logger.error("Error sending username reminder email: %s", type(e).__name__)
            return accepted

        ids = [u.id for u in matches]
        if result.ok:
            logger.info("API: username reminder sent for user(s) %s", ids)
        else:
            # Code only: Resend's message can echo the recipient. The full
            # detail is in Activity > Resend, which is where addresses belong.
            logger.warning(
                "API: username reminder NOT sent for user(s) %s: code=%s",
                ids,
                result.error_code,
            )

        return accepted


@users_ns.route("/<int:user_id>/max-sessions")
class UserMaxSessionsResource(Resource):
    """Set the simultaneous-stream limit on an EXISTING account.

    Upstream applies max_active_sessions only when an invitation is redeemed,
    which covers a first purchase but not a renewal: a buyer who upgrades tier
    already has an account, so without this the money is taken for "4
    dispositivos" and the account keeps whatever limit it had.
    """

    @api.doc("set_user_max_sessions", security="apikey")
    @api.expect(user_max_sessions_request)
    @api.response(200, "Limit applied", user_max_sessions_response)
    @api.response(400, "Invalid max_active_sessions", error_model)
    @api.response(401, "Invalid or missing API key", error_model)
    @api.response(404, "User not found", error_model)
    @api.response(
        502, "Media server refused or does not support the limit", error_model
    )
    @api.response(500, "Internal server error", error_model)
    @require_api_key
    def post(self, user_id):
        """Set a user's Jellyfin MaxActiveSessions (0 = unlimited)."""
        user = db.session.get(User, user_id)
        if not user:
            abort(404, error="User not found")
            return None  # Type narrowing: unreachable but helps type checker

        server = db.session.get(MediaServer, user.server_id)
        if not server:
            abort(404, error="Server not found for user")
            return None

        data = api.payload or {}
        max_sessions = data.get("max_active_sessions")
        # Reject bools explicitly: bool is a subclass of int in Python, so
        # `True` would otherwise sail through and be applied as a limit of 1.
        if isinstance(max_sessions, bool) or not isinstance(max_sessions, int):
            return {"error": "max_active_sessions must be an integer"}, 400
        if max_sessions < 0:
            return {"error": "max_active_sessions must be >= 0"}, 400

        try:
            client = get_client_for_media_server(server)
            setter = getattr(client, "set_max_active_sessions", None)
            if setter is None:
                # Not a hypothetical: only the Jellyfin/Emby client implements
                # this. Fail loudly rather than reporting a limit that was
                # never applied.
                return {
                    "error": f"{server.server_type} does not support session limits"
                }, 502

            logger.info(
                "API: setting max_active_sessions=%s for user %s",
                max_sessions,
                user_id,
            )
            if not setter(user.token, max_sessions):
                return {
                    "error": f"Media server refused the limit for user {user.username}"
                }, 502

            return {
                "message": f"User {user.username} limited to {max_sessions} session(s)",
                "max_active_sessions": max_sessions,
            }

        except Exception as e:
            logger.error("Error setting max sessions for user %s: %s", user_id, str(e))
            logger.error(traceback.format_exc())
            return {"error": "Internal server error"}, 500


@invitations_ns.route("")
class InvitationsListResource(Resource):
    @api.doc("list_invitations", security="apikey")
    @api.marshal_with(invitation_list_model)
    @api.response(401, "Invalid or missing API key", error_model)
    @api.response(500, "Internal server error", error_model)
    @require_api_key
    def get(self):
        """List all invitations with their current status and server information."""
        try:
            logger.info("API: Listing all invitations")

            invitations = Invitation.query.all()
            invitations_list = []

            for invitation in invitations:
                # Get servers associated with the invitation
                servers = []

                # Check new multi-server relationship first
                if invitation.servers:
                    servers = invitation.servers
                # Fall back to legacy single server field
                elif invitation.server_id:
                    server = db.session.get(MediaServer, invitation.server_id)
                    if server:
                        servers = [server]

                # Use server name resolver for display name logic
                display_info = get_display_name_info(servers)

                # Convert specific_libraries from string to list of integers
                specific_libraries = []
                if invitation.specific_libraries:
                    try:
                        # Parse comma-separated string to list of integers
                        specific_libraries = [
                            int(lib_id.strip())
                            for lib_id in invitation.specific_libraries.split(",")
                            if lib_id.strip().isdigit()
                        ]
                    except (ValueError, AttributeError):
                        # If parsing fails, use empty list
                        specific_libraries = []

                invitations_list.append(
                    {
                        "id": invitation.id,
                        "code": invitation.code,
                        "url": _generate_invitation_url(invitation.code),
                        "status": _calculate_invitation_status(invitation),
                        "created": invitation.created.isoformat()
                        if invitation.created
                        else None,
                        "expires": invitation.expires.isoformat()
                        if invitation.expires
                        else None,
                        "used_at": invitation.used_at.isoformat()
                        if invitation.used_at
                        else None,
                        "used_by": invitation.used_by,
                        "duration": str(invitation.duration)
                        if invitation.duration
                        else "unlimited",
                        "unlimited": invitation.unlimited,
                        "specific_libraries": specific_libraries,
                        "display_name": display_info["display_name"],
                        "server_names": display_info["server_names"],
                        "uses_global_setting": display_info["uses_global_setting"],
                        "max_active_sessions": invitation.max_active_sessions,
                    }
                )

            return {"invitations": invitations_list, "count": len(invitations_list)}

        except Exception as e:
            logger.error("Error listing invitations: %s", str(e))
            logger.error(traceback.format_exc())
            return {"error": "Internal server error"}, 500

    @api.doc("create_invitation", security="apikey")
    @api.expect(invitation_create_request)
    @api.response(201, "Invitation created successfully", invitation_create_response)
    @api.response(400, "Bad request - missing required fields", error_model)
    @api.response(401, "Invalid or missing API key", error_model)
    @api.response(500, "Internal server error", error_model)
    @require_api_key
    def post(self):
        """Create a new invitation."""
        try:
            logger.info("API: Creating new invitation")

            data = api.payload or {}
            server_ids = data.get("server_ids")

            if not server_ids:
                # Return available servers for selection
                servers = MediaServer.query.filter_by(verified=True).all()
                available_servers = [
                    {"id": s.id, "name": s.name, "server_type": s.server_type}
                    for s in servers
                ]
                # Return error response without marshalling
                response_data = {
                    "error": "Server selection is required. Please specify server_ids in request.",
                    "available_servers": available_servers,
                }
                from flask import jsonify, make_response

                return make_response(jsonify(response_data), 400)

            # Validate that all server IDs exist and are verified
            servers = MediaServer.query.filter(
                MediaServer.id.in_(server_ids), MediaServer.verified
            ).all()

            found_server_ids = {s.id for s in servers}
            invalid_ids = [sid for sid in server_ids if sid not in found_server_ids]

            if invalid_ids:
                from flask import jsonify, make_response

                response_data = {
                    "error": f"Server IDs {invalid_ids} not found or not verified"
                }
                return make_response(jsonify(response_data), 400)

            # Create a form-like object that create_invite expects
            class FormLike:
                def __init__(self, data):
                    self.data = data

                def get(self, key, default=None):
                    return self.data.get(key, default)

                def getlist(self, key):
                    val = self.data.get(key, [])
                    return (
                        val
                        if isinstance(val, list)
                        else [val]
                        if val is not None
                        else []
                    )

            # The storefront's free trial binds the invitation to the inbox it
            # already verified. Refused outright when malformed — an invitation
            # silently created WITHOUT the binding would let the trial be
            # redeemed under any address.
            bound_email = None
            if data.get("email") is not None:
                try:
                    bound_email = normalize_bound_email(data.get("email"))
                except ValueError as exc:
                    from flask import jsonify, make_response

                    return make_response(jsonify({"error": str(exc)}), 400)

            # Map expires_in_days to the format expected by create_invite
            expires_mapping = {1: "day", 7: "week", 30: "month"}
            expires_key = expires_mapping.get(data.get("expires_in_days"), "never")  # type: ignore

            form_data = FormLike(
                {
                    "server_ids": server_ids,
                    "expires": expires_key,
                    "duration": data.get("duration", "unlimited"),
                    "unlimited": data.get("unlimited", True),
                    "libraries": [
                        str(lid) for lid in data.get("library_ids", [])
                    ],  # Convert to strings
                    "allow_downloads": data.get("allow_downloads", False),
                    "allow_live_tv": data.get("allow_live_tv", False),
                    "allow_mobile_uploads": data.get("allow_mobile_uploads", False),
                    # Jellyfin transcoding toggles default ON (parity with the
                    # Create Invitation modal, which renders them checked).
                    "allow_transcode_audio": data.get("allow_transcode_audio", False),
                    "allow_transcode_video": data.get("allow_transcode_video", False),
                    "wizard_bundle_id": data.get("wizard_bundle_id"),
                    # Jellyfin max simultaneous streams. create_invite() calls
                    # .strip() on this, so coerce JSON ints/None to the string
                    # contract the web form uses. 0 = unlimited.
                    "max_active_sessions": (
                        str(data["max_active_sessions"])
                        if data.get("max_active_sessions") is not None
                        else None
                    ),
                    "bound_email": bound_email,
                }
            )

            invitation = create_invite(form_data)

            if invitation:
                server = db.session.get(MediaServer, server_ids[0])
                return {
                    "message": "Invitation created successfully",
                    "invitation": {
                        "id": invitation.id,
                        "code": invitation.code,
                        "url": _generate_invitation_url(invitation.code),
                        "expires": invitation.expires.isoformat()
                        if invitation.expires
                        else None,
                        "duration": str(invitation.duration)
                        if invitation.duration
                        else "unlimited",
                        "unlimited": invitation.unlimited,
                        "display_name": server.name if server else "Unknown",
                        "server_names": [server.name] if server else [],
                        "uses_global_setting": False,
                        "max_active_sessions": invitation.max_active_sessions,
                        # Echoed so the caller can tell this sauron honours the
                        # binding (an older one ignores `email` and omits this).
                        "bound_email": invitation.bound_email,
                    },
                }, 201
            from flask import jsonify, make_response

            return make_response(jsonify({"error": "Failed to create invitation"}), 500)

        except Exception as e:
            logger.error("Error creating invitation: %s", str(e))
            logger.error(traceback.format_exc())
            from flask import jsonify, make_response

            return make_response(jsonify({"error": "Internal server error"}), 500)


@invitations_ns.route("/<int:invitation_id>")
class InvitationResource(Resource):
    @api.doc("delete_invitation", security="apikey")
    @api.response(200, "Invitation deleted successfully", success_message_model)
    @api.response(401, "Invalid or missing API key", error_model)
    @api.response(404, "Invitation not found", error_model)
    @api.response(500, "Internal server error", error_model)
    @require_api_key
    def delete(self, invitation_id):
        """Delete a specific invitation."""
        # Find invitation first, outside try block
        invitation = db.session.get(Invitation, invitation_id)
        if not invitation:
            abort(404, error="Invitation not found")
            return None  # Type narrowing: unreachable but helps type checker

        try:
            logger.info("API: Deleting invitation %s", invitation_id)

            code = invitation.code
            db.session.delete(invitation)
            db.session.commit()

            return {"message": f"Invitation {code} deleted successfully"}

        except Exception as e:
            logger.error("Error deleting invitation %s: %s", invitation_id, str(e))
            logger.error(traceback.format_exc())
            return {"error": "Internal server error"}, 500


@invitations_ns.route("/<int:invitation_id>/disable-users")
class InvitationDisableUsersResource(Resource):
    @api.doc("disable_invitation_users", security="apikey")
    @api.response(200, "Redeemed users disabled")
    @api.response(401, "Invalid or missing API key", error_model)
    @api.response(404, "Invitation not found", error_model)
    @api.response(500, "Internal server error", error_model)
    @require_api_key
    def post(self, invitation_id):
        """Disable every user who redeemed this invitation.

        Chargeback/refund revocation: resolves the invitation→users mapping
        (the many-to-many `invitation_user` table; falls back to the legacy
        `used_by_id` column for pre-2025-08 rows) and disables each user on
        their media server — falling back to deleting the user when the
        server can't disable, same semantics as POST /users/<id>/disable.

        Call this BEFORE deleting the invitation: the mapping rows cascade
        away with the invitation (`ondelete="CASCADE"`).
        """
        invitation = db.session.get(Invitation, invitation_id)
        if not invitation:
            abort(404, error="Invitation not found")
            return None  # Type narrowing: unreachable but helps type checker

        try:
            users = list(invitation.users)
            # Legacy fallback: old rows only populated used_by_id.
            if not users and invitation.used_by:
                users = [invitation.used_by]

            results = []
            failed = []
            for user in users:
                logger.info(
                    "API: Disabling user %s (invitation %s revocation)",
                    user.id,
                    invitation_id,
                )
                if disable_user(user.id):
                    results.append(
                        {
                            "user_id": user.id,
                            "username": user.username,
                            "action": "disabled",
                        }
                    )
                else:
                    # Never escalate to deletion: revoking access must not be
                    # able to destroy the account. Report it so the caller can
                    # alert a human instead of assuming success.
                    logger.error(
                        "Disable failed for user %s (invitation %s) - refusing "
                        "to delete instead",
                        user.id,
                        invitation_id,
                    )
                    failed.append(
                        {
                            "user_id": user.id,
                            "username": user.username,
                            "action": "failed",
                        }
                    )

            # `count` stays the number of users actually DISABLED, so an older
            # caller that only reads count keeps reading a true number.
            return {"count": len(results), "users": results, "failed": failed}

        except Exception as e:
            logger.error(
                "Error disabling users for invitation %s: %s", invitation_id, str(e)
            )
            logger.error(traceback.format_exc())
            return {"error": "Internal server error"}, 500


@libraries_ns.route("")
class LibrariesResource(Resource):
    @api.doc("list_libraries", security="apikey")
    @api.marshal_with(library_list_model)
    @api.response(401, "Invalid or missing API key", error_model)
    @api.response(500, "Internal server error", error_model)
    @require_api_key
    def get(self):
        """List all available libraries across all servers."""
        try:
            logger.info("API: Listing all libraries")

            libraries = Library.query.all()

            # If no libraries exist, scan all servers to populate them
            if not libraries:
                logger.info("No libraries found, scanning all verified servers")
                servers = MediaServer.query.filter_by(verified=True).all()
                for server in servers:
                    try:
                        logger.info(f"Scanning libraries for server {server.name}")
                        from app.services.media.service import scan_libraries_for_server

                        library_data = scan_libraries_for_server(server)

                        # Create Library records for each scanned library
                        for external_id, name in library_data.items():
                            # Check if library already exists to avoid duplicates
                            existing = Library.query.filter_by(
                                external_id=external_id, server_id=server.id
                            ).first()

                            if not existing:
                                library = Library(
                                    external_id=external_id,
                                    name=name,
                                    server_id=server.id,
                                    enabled=True,
                                )
                                db.session.add(library)

                        db.session.commit()
                        logger.info(
                            f"Added {len(library_data)} libraries for server {server.name}"
                        )

                    except Exception as e:
                        logger.error(
                            f"Failed to scan libraries for server {server.name}: {e!s}"
                        )
                        # Continue with other servers even if one fails
                        continue

                # Re-query libraries after scanning
                libraries = Library.query.all()

            libraries_list = []

            for lib in libraries:
                # Get server name
                server = (
                    db.session.get(MediaServer, lib.server_id)
                    if lib.server_id
                    else None
                )
                server_name = server.name if server else "Unknown"

                libraries_list.append(
                    {
                        "id": lib.id,
                        "name": lib.name,
                        "external_id": lib.external_id,
                        "server_id": lib.server_id,
                        "server_name": server_name,
                        "enabled": lib.enabled,
                    }
                )

            return {"libraries": libraries_list, "count": len(libraries_list)}

        except Exception as e:
            logger.error("Error listing libraries: %s", str(e))
            logger.error(traceback.format_exc())
            return {"error": "Internal server error"}, 500


@servers_ns.route("")
class ServersResource(Resource):
    @api.doc("list_servers", security="apikey")
    @api.marshal_with(server_list_model)
    @api.response(401, "Invalid or missing API key", error_model)
    @api.response(500, "Internal server error", error_model)
    @require_api_key
    def get(self):
        """List all configured media servers."""
        try:
            logger.info("API: Listing all servers")

            servers = MediaServer.query.all()
            servers_list = [
                {
                    "id": server.id,
                    "name": server.name,
                    "server_type": server.server_type,
                    "server_url": server.url,
                    "external_url": getattr(server, "external_url", None),
                    "verified": server.verified,
                    "allow_downloads": getattr(server, "allow_downloads", False),
                    "allow_live_tv": getattr(server, "allow_live_tv", False),
                    "allow_mobile_uploads": getattr(
                        server, "allow_mobile_uploads", False
                    ),
                    "created_at": server.created_at.isoformat()
                    if hasattr(server, "created_at") and server.created_at
                    else None,
                }
                for server in servers
            ]

            return {"servers": servers_list, "count": len(servers_list)}

        except Exception as e:
            logger.error("Error listing servers: %s", str(e))
            logger.error(traceback.format_exc())
            return {"error": "Internal server error"}, 500


@api_keys_ns.route("")
class ApiKeysResource(Resource):
    @api.doc("list_api_keys", security="apikey")
    @api.marshal_with(api_key_list_model)
    @api.response(401, "Invalid or missing API key", error_model)
    @api.response(500, "Internal server error", error_model)
    @require_api_key
    def get(self):
        """List all active API keys (excluding the actual key values for security)."""
        try:
            logger.info("API: Listing all API keys")

            api_keys = ApiKey.query.filter_by(is_active=True).all()
            keys_list = [
                {
                    "id": key.id,
                    "name": key.name,
                    "created_at": key.created_at.isoformat()
                    if key.created_at
                    else None,
                    "last_used_at": key.last_used_at.isoformat()
                    if key.last_used_at
                    else None,
                    "created_by": getattr(key, "created_by", "admin"),
                }
                for key in api_keys
            ]

            return {"api_keys": keys_list, "count": len(keys_list)}

        except Exception as e:
            logger.error("Error listing API keys: %s", str(e))
            logger.error(traceback.format_exc())
            return {"error": "Internal server error"}, 500


@api_keys_ns.route("/<int:key_id>")
class ApiKeyResource(Resource):
    @api.doc("delete_api_key", security="apikey")
    @api.response(200, "API key deleted successfully", success_message_model)
    @api.response(401, "Invalid or missing API key", error_model)
    @api.response(404, "API key not found", error_model)
    @api.response(500, "Internal server error", error_model)
    @require_api_key
    def delete(self, key_id):
        """Delete a specific API key (soft delete - marks as inactive)."""
        # Find API key first, outside try block
        api_key = db.session.get(ApiKey, key_id)
        if not api_key:
            abort(404, error="API key not found")
            return None  # Type narrowing: unreachable but helps type checker

        try:
            logger.info("API: Deleting API key %s", key_id)

            # Check if trying to delete the currently used key
            auth_key = request.headers.get("X-API-Key")
            if auth_key:
                current_key_hash = hashlib.sha256(auth_key.encode()).hexdigest()
                if api_key.key_hash == current_key_hash:
                    return {
                        "error": "Cannot delete the API key currently being used"
                    }, 400

            key_name = api_key.name
            api_key.is_active = False
            db.session.commit()

            return {"message": f"API key '{key_name}' deleted successfully"}

        except Exception as e:
            logger.error("Error deleting API key %s: %s", key_id, str(e))
            logger.error(traceback.format_exc())
            return {"error": "Internal server error"}, 500


@users_ns.route("/<int:user_id>/reset-password")
class UserResetPasswordResource(Resource):
    @api.doc("create_password_reset_token", security="apikey")
    @api.response(
        200, "Password reset link created successfully", success_message_model
    )
    @api.response(401, "Invalid or missing API key or session", error_model)
    @api.response(404, "User not found", error_model)
    @api.response(500, "Internal server error", error_model)
    @require_api_key_or_session
    def post(self, user_id):
        """Create a password reset token and link for a specific user.

        Returns a secure link that the user can use to reset their password.
        The link expires after 24 hours.
        Can be authenticated via API key (X-API-Key header) or admin session.
        """
        from app.services.password_reset import create_reset_token

        user = db.session.get(User, user_id)
        if not user:
            abort(404, error="User not found")
            return None  # Type narrowing: unreachable but helps type checker

        try:
            token = create_reset_token(user.id)
            if not token:
                return {"error": "Failed to create password reset token"}, 500

            # Generate the reset URL - always return just the path
            # The frontend will construct the full URL if needed
            reset_path = f"/reset/{token.code}"

            return {
                "message": f"Password reset link created for {user.username}",
                "code": token.code,
                "url": reset_path,
                "expires_at": token.expires_at.isoformat(),
            }

        except Exception as e:
            logger.error("Error creating reset token for user %s: %s", user_id, str(e))
            logger.error(traceback.format_exc())
            return {"error": "Internal server error"}, 500
