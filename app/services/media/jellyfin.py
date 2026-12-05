import datetime
import logging
import re
from typing import TYPE_CHECKING, Any

import requests
import structlog
from flask_babel import lazy_gettext as _l
from sqlalchemy import or_

from app.extensions import db
from app.models import Invitation, Library, User
from app.services.invites import is_invite_valid

from .auth_headers import media_browser_auth_headers
from .client_base import RestApiMixin, register_media_client

if TYPE_CHECKING:
    from app.services.media.user_details import MediaUserDetails

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,7}$")

# Wrong passwords a new account tolerates before Jellyfin disables it; -1 means
# never. Measured on tv.neexy.net (Jellyfin 12.1): -1 took ten wrong passwords
# without locking, 5 locked on the fifth. A lockout has no duration and a
# customer typing on a TV remote hits it easily, so it stays off. Written
# explicitly so a changed server default cannot start locking people out.
LOGIN_ATTEMPTS_BEFORE_LOCKOUT = -1

# ── Home screen sections (User → Settings → Home) ────────────────────────────
# Jellyfin keeps the Home screen layout in DisplayPreferences, not in the user
# Policy or Configuration. jellyfin-web reads and writes it under the fixed
# display-preferences id "usersettings" with client "emby" — that client string
# is what jellyfin-web itself sends (CLIENT_ID = 'emby' in userSettings.js), NOT
# a copy-paste slip from the Emby back-end. Changing it writes to a bucket the
# user's client never reads. jellyfin-roku reads that same bucket, by the same
# id and client (source/utils/session.bs, LoadUserPreferences).
HOME_PREFS_ID = "usersettings"
HOME_PREFS_CLIENT = "emby"
HOME_SECTION_NONE = "none"

# Sauron used to blank all ten sections on every account it created. On the TV
# that produced a Home screen with nothing on it: jellyfin-roku only falls back
# to its own defaults when `homesection0` is ABSENT (session.bs,
# SaveUserHomeSections), and it skips every section reading "none" (HomeRows.bs,
# processUserSections) — so a blanked account got no rows, no library tiles, no
# navigation, just the top bar. It went unnoticed on the web client because
# there the libraries stay reachable from the sidebar regardless of the Home.
#
# Sauron no longer writes this at all. An untouched account has no homesection
# keys and every client applies its own defaults, which is the state of the
# accounts that were never provisioned through here. What remains below is the
# repair for the ones blanked before that change.
#
# Measured against Jellyfin 10.11.11, because the original assumption was the
# opposite and wrong: POSTing DisplayPreferences with the homesection keys
# OMITTED returns 204 and LEAVES THE STORED VALUES ALONE. It does not clear
# them. So a blanked account cannot be returned to its pristine, key-less state
# — the only way out is to write real section names over the blanks.
#
# The set below is Jellyfin's own default (DEFAULT_SECTIONS in jellyfin-web's
# src/types/homeSectionType.ts, which the file documents as mirroring the
# server's DisplayPreferencesController). Both the web client and Roku
# understand every name in it.
DEFAULT_HOME_SECTIONS = (
    "smalllibrarytiles",
    "resume",
    "resumeaudio",
    "resumebook",
    "livetv",
    "nextup",
    "latestmedia",
    "none",
    "none",
    "none",
)

# jellyfin-roku only reads sections 0-7 (HomeRows.bs loops `for i = 0 to 7`), so
# those are the ones that decide whether the TV has anything to draw. Sections 8
# and 9 exist for newer jellyfin-web and cannot rescue a blank Roku Home.
ROKU_HOME_SECTION_COUNT = 8

# ── Playlists library ────────────────────────────────────────────────────────
# Never grant Jellyfin's Playlists folder to a provisioned account. Matched on
# CollectionType rather than on the display name, because library names are
# whatever the admin called them and are usually localised ("Peliculas",
# "Documentales") — a name match would be fragile on exactly the servers that
# need this.
#
# Caveat worth knowing: this keeps Playlists out of EnabledFolders, but Jellyfin
# exempts it from that check anyway — Folder.IsVisible only consults
# EnabledFolders/BlockedMediaFolders when `this is ICollectionFolder && this is
# not BasePluginFolder`, and PlaylistsFolder derives from BasePluginFolder. What
# actually hides the library is UserViewManager.GetUserViews, which skips a
# playlists/boxsets folder unless the user can see at least one item inside it.
# So this is correct hygiene and the right thing to send, but it is not on its
# own a guarantee — that part lives in Jellyfin's own configuration.
PLAYLISTS_COLLECTION_TYPE = "playlists"

# ── Music library ────────────────────────────────────────────────────────────
# Every new account gets every music library, on top of whatever the invitation
# lists: neexy sends only the libraries enabled in sauron, and an admin's
# invitation may name a subset, but Music is part of every membership. Matched
# on CollectionType for the same reason as Playlists: the name is localised.
# Playlists need no permission of their own in Jellyfin (any account can create
# them); what an account needs is to see the songs, which this grants. Coming
# off the renewal screen adds it too, since older snapshots predate it.
MUSIC_COLLECTION_TYPE = "music"

# ── Renewal screen ───────────────────────────────────────────────────────────
# A lapsed account on the renewal screen keeps its sign-in but sees only this
# library: empty, its artwork the "Membresía vencida" card with the renewal QR
# code. Matched by name, created by hand in Jellyfin (no media path; the
# artwork uploaded as Primary/Thumb/Backdrop). Without it a restricted account
# simply sees no libraries.
#
# Why not IsDisabled: it kills the token the TV holds, and a re-enable does not
# revive it, so every renewal meant signing in again on the TV; and while
# disabled, Moonfin 2.5.1 answers the login with "Connection failed
# (badResponse): HTTP 403" and nothing about renewing. Measured on Jellyfin 12.1:
# with only this library in EnabledFolders the same token gets 404 on any other
# item's page, PlaybackInfo and download, and Continue Watching, search and the
# library list leave them out.
RENEWAL_LIBRARY_NAME = "Membresía vencida"

# The policy fields the renewal screen overrides, and so the only ones saved and
# put back. A renewal into a bigger plan writes MaxActiveSessions while the
# account is still restricted; restoring a whole saved policy would undo that.
RESTRICTED_POLICY_FIELDS = (
    "EnableAllFolders",
    "EnabledFolders",
    "EnableLiveTvAccess",
    "EnableContentDownloading",
    "EnableAllChannels",
    "EnabledChannels",
)


def _is_renewal_library(folder: dict) -> bool:
    return folder.get("Name") == RENEWAL_LIBRARY_NAME


def _with_music(folder_ids: list[str], folders: list[dict]) -> list[str]:
    """``folder_ids`` plus every music library not already in it, in that order."""
    return folder_ids + [
        folder["Id"]
        for folder in folders
        if (folder.get("CollectionType") or "").lower() == MUSIC_COLLECTION_TYPE
        and folder["Id"] not in folder_ids
    ]


def _grantable_folder_ids(folders: list[dict]) -> list[str]:
    """Every library a member may be given: not Playlists, not the renewal screen."""
    return [
        folder["Id"]
        for folder in folders
        if (folder.get("CollectionType") or "").lower() != PLAYLISTS_COLLECTION_TYPE
        and not _is_renewal_library(folder)
    ]


# ── Media-user credential verification ───────────────────────────────────────
# Identifies sauron to Jellyfin on AuthenticateByName and on the logout that
# follows it. Jellyfin refuses AuthenticateByName without a client-identification
# Authorization header, and the DeviceId is what ties the two calls to the same
# session so the token can be revoked again. Kept distinct from any real client
# string so these sessions are recognisable in Jellyfin's dashboard.
VERIFY_CLIENT = "sauron"
VERIFY_DEVICE = "sauron-verify"
VERIFY_DEVICE_ID = "sauron-credential-check"
VERIFY_VERSION = "1.0.0"

# Shorter than RestApiMixin's 60s: this call sits in front of a checkout form,
# where a hung media server should fail fast rather than hold the buyer.
VERIFY_TIMEOUT_SECONDS = 15

# ── Quick Connect ────────────────────────────────────────────────────────────
# Deliberately NOT the VERIFY_* constants above. Both identify sauron to
# Jellyfin, but they are different jobs with different lifetimes: the verify
# session is opened and revoked inside one request, while authorising a Quick
# Connect code hands a long-lived token to somebody's television. Sharing a
# DeviceId would put both under one row in Jellyfin's dashboard, so revoking a
# credential check would also kick the TV off.
QC_CLIENT = "sauron"
QC_DEVICE = "sauron-quick-connect"
QC_DEVICE_ID = "sauron-quick-connect"
QC_VERSION = "1.0.0"

# Same reasoning as VERIFY_TIMEOUT_SECONDS: a person is staring at a spinner on
# their phone with the code already on screen, and the code itself expires in
# minutes. Waiting a full minute on a hung server helps nobody.
QC_TIMEOUT_SECONDS = 15
# Lower-cased fragment of Jellyfin's SecurityException when an account is
# already on all the sessions its MaxActiveSessions allows.
SESSION_LIMIT_MESSAGE = "maximum number of sessions"

# Much shorter, and deliberately so. The availability probe runs while RENDERING
# the wizard page — the first thing a buyer sees after paying — so a slow
# Jellyfin would hold that page blank for the whole timeout. Authorising is a
# button the buyer chose to press and can afford to wait on; this is not. On a
# timeout the step degrades to username and password, which still works.
QC_PROBE_TIMEOUT_SECONDS = 3

# ── Moonbase server messages ─────────────────────────────────────────────────
# Moonbase (github.com/Moonfin-Client/Plugin), the Moonfin companion plugin,
# stores admin messages inside its XML plugin configuration. Up to 2.2.0 it
# saves whatever text it is given: a character XML 1.0 cannot carry is written
# without complaint but fails the strict read on the next load, and Jellyfin
# answers an unreadable plugin config by silently replacing EVERY Moonbase
# setting with defaults. Fixed upstream after 2.2.0 (commit 2c378e60), so the
# text is cleaned here until the server runs a release that has it.
MOONBASE_MESSAGES_PATH = "/Moonfin/Admin/Messages"
_XML_ILLEGAL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff￾￿]")
# Moonbase's caps, counted as .NET counts string length — UTF-16 code units, so
# an emoji is 2. Past them it cuts with Substring, which can split an emoji into
# the lone surrogate that corrupts the config; callers get a ValueError instead.
MOONBASE_TITLE_MAX = 120
MOONBASE_BODY_MAX = 2000
_MOONBASE_MESSAGE_ID = re.compile(r"[A-Za-z0-9-]+")


def _xml_safe(text: str) -> str:
    return _XML_ILLEGAL_CHARS.sub("", text)


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


@register_media_client("jellyfin")
class JellyfinClient(RestApiMixin):
    """Wrapper around the Jellyfin REST API using credentials from Settings."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("url_key", "server_url")
        kwargs.setdefault("token_key", "api_key")
        super().__init__(*args, **kwargs)

    def _headers(self) -> dict[str, str]:  # type: ignore
        """Return default headers for Jellyfin API requests."""
        return media_browser_auth_headers(self.token)

    def libraries(self) -> dict[str, str]:
        """Return mapping of library_id → library_name.

        Raises on failure rather than returning an empty dict. Swallowing here
        made an unreachable Jellyfin indistinguishable from a server that
        genuinely has no libraries, and `scan_all_server_libraries` reads the
        latter as "every library disappeared" — deleting and disabling rows,
        permanently and silently. See tests/test_library_scanning.py.
        """
        items = self.get("/Library/MediaFolders").json()["Items"]
        return {
            item["Id"]: item["Name"] for item in items if not _is_renewal_library(item)
        }

    def scan_libraries(
        self, url: str | None = None, token: str | None = None
    ) -> dict[str, str]:
        """Scan available libraries on this Jellyfin server.

        Args:
            url: Optional server URL override
            token: Optional API token override

        Returns:
            dict: Library name -> library ID mapping
        """
        try:
            if url and token:
                response = requests.get(
                    f"{url.rstrip('/')}/Library/MediaFolders",
                    headers=media_browser_auth_headers(token),
                    timeout=10,
                )
                response.raise_for_status()
                items = response.json()["Items"]
            else:
                items = self.get("/Library/MediaFolders").json()["Items"]

            # The renewal screen is never something an invitation can grant.
            return {
                item["Name"]: item["Id"]
                for item in items
                if not _is_renewal_library(item)
            }
        except Exception as exc:
            logging.warning("Jellyfin: failed to scan libraries – %s", exc)
            return {}

    def create_user(self, username: str, password: str) -> str:
        return self.post(
            "/Users/New", json={"Name": username, "Password": password}
        ).json()["Id"]

    def set_policy(self, user_id: str, policy: dict) -> None:
        self.post(f"/Users/{user_id}/Policy", json=policy)

    def get_home_sections(self, user_id: str) -> dict[str, str]:
        """Return the stored ``homesection*`` entries for a user.

        Comes back empty when no Home layout was ever written to the account,
        which is exactly the state every client reads as "apply my defaults".

        Only meaningful for Jellyfin. EmbyClient subclasses JellyfinClient and
        so inherits this, but Emby stores display preferences differently.
        """
        params = {"userId": user_id, "client": HOME_PREFS_CLIENT}
        prefs = self.get(f"/DisplayPreferences/{HOME_PREFS_ID}", params=params).json()
        custom_prefs = prefs.get("CustomPrefs") or {}
        return {
            key: value
            for key, value in custom_prefs.items()
            if key.startswith("homesection")
        }

    def home_screen_is_blank(self, user_id: str) -> bool:
        """True when every section the Roku app reads is "none".

        That is the signature sauron used to leave behind, and it is what makes
        the TV draw an empty Home. An account that never had sections written
        answers False: absent keys are the healthy state, not a blanked one.
        """
        sections = self.get_home_sections(user_id)
        if not sections:
            return False

        return all(
            (sections.get(f"homesection{index}") or HOME_SECTION_NONE)
            == HOME_SECTION_NONE
            for index in range(ROKU_HOME_SECTION_COUNT)
        )

    def restore_default_home_sections(self, user_id: str) -> None:
        """Write Jellyfin's own default Home layout over a blanked account.

        Read-modify-write that keeps every unrelated preference: the POST
        replaces the whole document, so dropping the rest would take the
        member's playback and Live TV settings with it.

        Raises on transport errors; the caller decides whether that is fatal.
        """
        params = {"userId": user_id, "client": HOME_PREFS_CLIENT}
        prefs = self.get(f"/DisplayPreferences/{HOME_PREFS_ID}", params=params).json()

        custom_prefs = {
            **(prefs.get("CustomPrefs") or {}),
            **{
                f"homesection{index}": name
                for index, name in enumerate(DEFAULT_HOME_SECTIONS)
            },
        }

        self.post(
            f"/DisplayPreferences/{HOME_PREFS_ID}",
            params=params,
            json={**prefs, "CustomPrefs": custom_prefs},
        )

    def delete_user(self, user_id: str) -> None:
        self.delete(f"/Users/{user_id}")

    def get_user(self, jf_id: str) -> dict:
        """Get user info in legacy format for backward compatibility."""
        details = self.get_user_details(jf_id)
        return {
            "Name": details.username,
            "Id": details.user_id,
            "Email": details.email,
            "Policy": {
                "IsAdministrator": details.is_admin,
                "EnableContentDownloading": details.allow_downloads,
                "EnableLiveTvAccess": details.allow_live_tv,
                "AllowCameraUpload": details.allow_camera_upload,
            },
            "Configuration": {},
        }

    def get_user_details(self, user_identifier: str | int) -> "MediaUserDetails":
        """Get detailed user information from database (no API calls)."""
        from app.services.media.user_details import MediaUserDetails, UserLibraryAccess

        jf_id = str(user_identifier)
        if not (
            user := User.query.filter_by(token=jf_id, server_id=self.server_id).first()
        ):
            raise ValueError(f"No user found with id {jf_id}")

        # Build library access from stored names
        library_access = None
        if library_names := user.get_accessible_libraries():
            libs_by_name = {
                lib.name: lib
                for lib in Library.query.filter(
                    Library.server_id == self.server_id, Library.name.in_(library_names)
                ).all()
            }
            library_access = [
                UserLibraryAccess(
                    library_id=lib.external_id
                    if (lib := libs_by_name.get(name))
                    else f"jf_{name}",
                    library_name=name,
                    has_access=True,
                )
                for name in library_names
            ]

        return MediaUserDetails(
            user_id=user.token,
            username=user.username,
            email=user.email,
            is_admin=user.is_admin or False,
            is_enabled=True,
            created_at=None,
            last_active=None,
            allow_downloads=user.allow_downloads or False,
            allow_live_tv=user.allow_live_tv or False,
            allow_camera_upload=user.allow_camera_upload or False,
            library_access=library_access,
        )

    def update_user(self, jf_id: str, form: dict) -> dict | None:
        current = self.get_user(jf_id)

        for key, val in form.items():
            for section in ("Policy", "Configuration"):
                if key in current[section]:
                    target = current[section][key]
                    if isinstance(target, bool):
                        val = val == "True"
                    elif isinstance(target, int):
                        val = int(val) if isinstance(val, str | int) else 0
                    elif isinstance(target, list):
                        val = (
                            []
                            if val == ""
                            else (val.split(", ") if isinstance(val, str) else [])
                        )
                    current[section][key] = val

        return self.post(f"/Users/{jf_id}", json=current).json()

    def update_user_permissions(
        self, _user_identifier: str, _permissions: dict[str, bool]
    ) -> bool:
        """Update user permissions on Jellyfin.

        Args:
            _user_identifier: User's Jellyfin ID (external_id from database)
            _permissions: Dict with keys: allow_downloads, allow_live_tv, allow_camera_upload

        Returns:
            bool: True if successful, False otherwise
        """
        try:
            # Get current policy
            raw_user = self.get(f"/Users/{_user_identifier}").json()
            if not raw_user:
                logging.error(f"Jellyfin: User {_user_identifier} not found")
                return False

            current_policy = raw_user.get("Policy", {})

            # Update permissions
            current_policy["EnableContentDownloading"] = _permissions.get(
                "allow_downloads", False
            )
            current_policy["EnableLiveTvAccess"] = _permissions.get(
                "allow_live_tv", False
            )
            # Jellyfin doesn't have a direct camera upload setting, but we keep the interface consistent
            # Store it in a comment field if needed in the future

            # Update policy
            response = self.post(
                f"/Users/{_user_identifier}/Policy", json=current_policy
            )
            success = response.status_code in {204, 200}

            if success:
                logging.info(
                    f"Successfully updated permissions for Jellyfin user {_user_identifier}"
                )
            return success

        except Exception as e:
            logging.error(
                f"Failed to update Jellyfin permissions for {_user_identifier}: {e}"
            )
            return False

    def update_user_libraries(
        self, _user_identifier: str, _library_names: list[str] | None
    ) -> bool:
        """Update user's library access on Jellyfin.

        Args:
            _user_identifier: User's Jellyfin ID (external_id from database)
            _library_names: List of library names to grant access to, or None for all libraries

        Returns:
            bool: True if successful, False otherwise
        """
        try:
            # Get current policy
            raw_user = self.get(f"/Users/{_user_identifier}").json()
            if not raw_user:
                logging.error(f"Jellyfin: User {_user_identifier} not found")
                return False

            current_policy = raw_user.get("Policy", {})

            # Get library external IDs from database
            folder_ids = []
            if _library_names is not None:
                logging.info(f"JELLYFIN: Requested libraries: {_library_names}")
                libraries = (
                    Library.query.filter_by(server_id=self.server_id)
                    .filter(Library.name.in_(_library_names))
                    .all()
                )

                for lib in libraries:
                    folder_ids.append(lib.external_id)
                    logging.info(f"  ✓ {lib.name} -> {lib.external_id}")

                # Check for missing libraries
                found_names = {lib.name for lib in libraries}
                missing = set(_library_names) - found_names
                for name in missing:
                    logging.warning(
                        f"  ✗ Library '{name}' not found in database (scan libraries to fix)"
                    )

                logging.info(f"JELLYFIN: Converted to folder IDs: {folder_ids}")
            all_libraries = _library_names is None
            if all_libraries:
                # EnableAllFolders would also show the renewal screen, so when
                # that library exists "all" becomes an explicit list without it.
                folders = self.get("/Library/MediaFolders").json()["Items"]
                if any(_is_renewal_library(folder) for folder in folders):
                    all_libraries = False
                    folder_ids = _grantable_folder_ids(folders)
                logging.info(f"JELLYFIN: Granting all libraries: {folder_ids or 'ALL'}")

            # Update policy with library access
            current_policy["EnableAllFolders"] = all_libraries
            current_policy["EnabledFolders"] = [] if all_libraries else folder_ids

            # Update policy
            response = self.post(
                f"/Users/{_user_identifier}/Policy", json=current_policy
            )
            success = response.status_code in {204, 200}

            if success:
                logging.info(
                    f"Successfully updated library access for Jellyfin user {_user_identifier}"
                )
            return success

        except Exception as e:
            logging.error(
                f"Failed to update Jellyfin library access for {_user_identifier}: {e}"
            )
            return False

    def reset_password(self, user_identifier: str, new_password: str) -> bool:
        """Reset a Jellyfin user's password using the REST API.

        Args:
            user_identifier: Jellyfin user ID
            new_password: The new password to set

        Returns:
            bool: True if the operation succeeded, False otherwise
        """
        try:
            # Reuse the same contract as Emby: POST /Users/{id}/Password
            payload = {
                "NewPw": new_password,
                "CurrentPassword": "",
                "CurrentPw": "",
                "ResetPassword": False,
            }
            resp = self.post(f"/Users/{user_identifier}/Password", json=payload)
            success = resp.status_code in {200, 204}
            if success:
                logging.info(f"Password reset for Jellyfin user {user_identifier}")
            else:
                logging.warning(
                    f"Failed to reset Jellyfin password for {user_identifier}: HTTP {resp.status_code}"
                )
            return success
        except Exception as e:
            logging.error(
                f"Error resetting Jellyfin password for {user_identifier}: {e}"
            )
            return False

    def enable_user(self, user_id: str) -> bool:
        """Enable a user account on Jellyfin.

        Args:
            user_id: The user's Jellyfin ID

        Returns:
            bool: True if the user was successfully enabled, False otherwise
        """
        try:
            raw_user = self.get(f"/Users/{user_id}").json()
            if not raw_user:
                return False

            policy = raw_user.get("Policy", {})
            policy["IsDisabled"] = False

            response = self.post(f"/Users/{user_id}/Policy", json=policy)
            return response.status_code in {204, 200}
        except Exception as e:
            structlog.get_logger().error(f"Failed to enable Jellyfin user: {e}")
            return False

    def disable_user(self, user_id: str) -> bool:
        """Disable a user account on Jellyfin.

        Args:
            user_id: The user's Jellyfin ID

        Returns:
            bool: True if the user was successfully disabled, False otherwise
        """
        try:
            raw_user = self.get(f"/Users/{user_id}").json()
            if not raw_user:
                return False

            policy = raw_user.get("Policy", {})
            policy["IsDisabled"] = True

            response = self.post(f"/Users/{user_id}/Policy", json=policy)
            return response.status_code in {204, 200}
        except Exception as e:
            structlog.get_logger().error(f"Failed to disable Jellyfin user: {e}")
            return False

    def renewal_library_id(self, folders: list[dict] | None = None) -> str | None:
        """Id of the "Membresía vencida" library, or None when it does not exist."""
        if folders is None:
            folders = self.get("/Library/MediaFolders").json()["Items"]
        return next((f["Id"] for f in folders if _is_renewal_library(f)), None)

    def restrict_user(self, user_id: str, *, lift_disable: bool = False) -> dict | None:
        """Put the account on the renewal screen; return what it overrode.

        The account sees only the renewal library: no other library, Live TV,
        channel or download. Read-modify-write on the whole Policy, like
        enable_user: the endpoint replaces the document.

        ``lift_disable`` turns IsDisabled off, which is how members the expiry
        sweep disabled before the switch get their sign-in back. Only the caller
        knows whether that disable was sauron's own; a lockout or an admin's ban
        in Jellyfin must stay, so the default leaves IsDisabled alone.

        Returns the RESTRICTED_POLICY_FIELDS as they were, for unrestrict_user,
        or None when Jellyfin refused. Callers must not restrict an account that
        is already restricted: the snapshot would be the restricted policy.
        """
        try:
            policy = self.get(f"/Users/{user_id}").json()["Policy"]
            snapshot = {field: policy.get(field) for field in RESTRICTED_POLICY_FIELDS}
            renewal = self.renewal_library_id()
            policy.update(
                EnableAllFolders=False,
                EnabledFolders=[renewal] if renewal else [],
                EnableLiveTvAccess=False,
                EnableContentDownloading=False,
                EnableAllChannels=False,
                EnabledChannels=[],
            )
            if lift_disable:
                policy["IsDisabled"] = False
            self.post(f"/Users/{user_id}/Policy", json=policy)
            return snapshot
        except Exception as e:
            structlog.get_logger().error(f"Failed to restrict Jellyfin user: {e}")
            return None

    def unrestrict_user(
        self,
        user_id: str,
        snapshot: dict | None,
        fallback_folders: list[str] | None = None,
    ) -> bool:
        """Take the account off the renewal screen and turn it on.

        Puts back only the saved fields. When the snapshot carries no library —
        lost, unreadable, or taken of an already-restricted policy (Jellyfin
        applied a restriction sauron never recorded) — the account gets
        ``fallback_folders``, the libraries its invitation granted, and only
        without those every library a member may have. Never nothing: the
        member just paid.
        """
        try:
            policy = self.get(f"/Users/{user_id}").json()["Policy"]
            folders = self.get("/Library/MediaFolders").json()["Items"]
            renewal = self.renewal_library_id(folders)
            restored = {
                field: snapshot[field]
                for field in RESTRICTED_POLICY_FIELDS
                if snapshot and field in snapshot
            }
            restored["EnabledFolders"] = [
                folder
                for folder in restored.get("EnabledFolders") or []
                if folder != renewal
            ]
            if not restored.get("EnableAllFolders") and not restored["EnabledFolders"]:
                grantable = _grantable_folder_ids(folders)
                planned = [f for f in fallback_folders or [] if f in grantable]
                restored["EnableAllFolders"] = False
                restored["EnabledFolders"] = planned or grantable
                logging.error(
                    "Jellyfin user %s came off the renewal screen without a usable "
                    "snapshot; granted %s",
                    user_id,
                    "the invitation's libraries" if planned else "every library",
                )
            if not restored.get("EnableAllFolders"):
                # A snapshot taken before Music was granted to every member
                # would otherwise bring a renewing member back without it.
                restored["EnabledFolders"] = _with_music(
                    restored["EnabledFolders"], folders
                )
            policy.update(restored, IsDisabled=False)
            self.post(f"/Users/{user_id}/Policy", json=policy)
            return True
        except Exception as e:
            structlog.get_logger().error(f"Failed to unrestrict Jellyfin user: {e}")
            return False

    def end_sessions_with_notice(self, user_id: str, header: str, text: str) -> int:
        """Stop what the user is playing and tell every open session why.

        Best-effort and never raises: the restriction already happened. Returns
        how many sessions got the message.
        """
        try:
            sessions = self.get("/Sessions").json() or []
        except Exception as e:
            structlog.get_logger().warning(f"Could not list Jellyfin sessions: {e}")
            return 0

        told = 0
        for session in sessions:
            if session.get("UserId") != user_id or not session.get("Id"):
                continue
            session_id = session["Id"]
            try:
                if session.get("NowPlayingItem"):
                    self.post(f"/Sessions/{session_id}/Playing/Stop")
                self.post(
                    f"/Sessions/{session_id}/Message",
                    json={"Header": header, "Text": text, "TimeoutMs": 30000},
                )
                told += 1
            except Exception as e:
                structlog.get_logger().warning(
                    f"Could not end Jellyfin session {session_id}: {e}"
                )
        return told

    def get_max_active_sessions(self, user_id: str) -> int | None:
        """Read the LIVE `MaxActiveSessions` (0 = unlimited) from Jellyfin.

        Returns None when it can't be established, so the credential check
        can tell "no limit" apart from "don't know" and never restore a value
        it guessed.
        """
        try:
            raw_user = self.get(f"/Users/{user_id}").json()
            if not raw_user:
                return None
            value = raw_user.get("Policy", {}).get("MaxActiveSessions", 0)
            return value if isinstance(value, int) else None
        except Exception as e:
            structlog.get_logger().error(f"Failed to read Jellyfin session limit: {e}")
            return None

    def is_user_disabled(self, user_id: str) -> bool | None:
        """Read the LIVE `IsDisabled` flag from Jellyfin.

        Returns None when the answer can't be established (transport error,
        missing user) so callers can tell "not disabled" apart from "don't
        know" — the credential-verification path must never act on a guess.
        """
        try:
            raw_user = self.get(f"/Users/{user_id}").json()
            if not raw_user:
                return None
            return bool(raw_user.get("Policy", {}).get("IsDisabled", False))
        except Exception as e:
            structlog.get_logger().error(f"Failed to read Jellyfin user policy: {e}")
            return None

    def authenticate_user(
        self, username: str, password: str
    ) -> tuple[bool, int | None, str | None]:
        """Check a media user's OWN password against Jellyfin.

        Returns ``(ok, http_status, access_token)``.

        Deliberately bypasses ``RestApiMixin.post``: that helper calls
        ``raise_for_status()``, and here a rejected password is an expected
        answer rather than a transport fault. It also needs a DIFFERENT
        Authorization header — client identification with no token, because
        proving the password is the whole point of the call.

        The status code is returned for ONE internal purpose: telling a
        lockout we caused apart from an account that was already disabled
        before we knocked (see app/services/credentials.py). Jellyfin maps the
        two distinctly — Jellyfin.Api/Middleware/ExceptionMiddleware.cs:

            401 AuthenticationException — unknown user OR wrong password
            403 SecurityException       — account exists but is disabled

        That difference is a user-enumeration oracle, so it must NEVER reach an
        API response. Callers collapse it to a single generic answer.
        """
        if self.url is None:
            return False, None, None

        url = f"{self.url.rstrip('/')}/Users/AuthenticateByName"
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            # Jellyfin rejects AuthenticateByName without a client-identification
            # header. No token goes in it — this request IS the authentication.
            "Authorization": (
                f'MediaBrowser Client="{VERIFY_CLIENT}", '
                f'Device="{VERIFY_DEVICE}", '
                f'DeviceId="{VERIFY_DEVICE_ID}", '
                f'Version="{VERIFY_VERSION}"'
            ),
        }
        try:
            # NOTE: the password appears only in this body. It is never logged,
            # never placed in a URL or header, and never persisted.
            response = requests.post(
                url,
                headers=headers,
                json={"Username": username, "Pw": password},
                timeout=VERIFY_TIMEOUT_SECONDS,
            )
        except Exception as e:
            structlog.get_logger().error(f"Jellyfin authentication request failed: {e}")
            return False, None, None

        if response.status_code != 200:
            return False, response.status_code, None

        try:
            token = response.json().get("AccessToken")
        except Exception:
            token = None
        return True, 200, token

    def logout_token(self, access_token: str) -> None:
        """Revoke the session that `authenticate_user` just opened.

        Best effort: a leaked-but-unused session is far less bad than failing a
        verification that already succeeded, so this never raises.
        """
        if self.url is None:
            return
        try:
            requests.post(
                f"{self.url.rstrip('/')}/Sessions/Logout",
                headers={
                    "Authorization": (
                        f'MediaBrowser Token="{access_token}", '
                        f'Client="{VERIFY_CLIENT}", '
                        f'Device="{VERIFY_DEVICE}", '
                        f'DeviceId="{VERIFY_DEVICE_ID}", '
                        f'Version="{VERIFY_VERSION}"'
                    )
                },
                timeout=VERIFY_TIMEOUT_SECONDS,
            )
        except Exception as e:
            structlog.get_logger().warning(f"Could not revoke Jellyfin session: {e}")

    def _quick_connect_headers(self) -> dict[str, str]:
        """Authorization header for the Quick Connect calls.

        Fuller than `media_browser_auth_headers`: the admin API key alone
        authenticates the call, but the client identification is what makes the
        resulting session recognisable in Jellyfin's dashboard as "authorised by
        sauron" rather than an anonymous token.
        """
        return {
            "Accept": "application/json",
            "Authorization": (
                f'MediaBrowser Token="{self.token}", '
                f'Client="{QC_CLIENT}", '
                f'Device="{QC_DEVICE}", '
                f'DeviceId="{QC_DEVICE_ID}", '
                f'Version="{QC_VERSION}"'
            ),
        }

    def quick_connect_enabled(self) -> bool:
        """Is Quick Connect switched on for this server?

        An admin can turn it off under Dashboard → General at any moment, which
        would leave the wizard offering a code box that can never succeed.
        Callers use this to fall back to username and password instead.

        Answers False on any transport fault: an unreachable server is not a
        server that can complete a Quick Connect handshake either.
        """
        if self.url is None:
            return False

        try:
            response = requests.get(
                f"{self.url.rstrip('/')}/QuickConnect/Enabled",
                headers=self._quick_connect_headers(),
                timeout=QC_PROBE_TIMEOUT_SECONDS,
            )
        except Exception as e:
            structlog.get_logger().warning(
                f"Jellyfin: could not read Quick Connect state – {e}"
            )
            return False

        if response.status_code != 200:
            return False
        return response.text.strip().lower() == "true"

    def authorize_quick_connect(
        self, code: str, jellyfin_user_id: str
    ) -> tuple[bool, str | None]:
        """Approve a device's Quick Connect *code* on behalf of a user.

        This is the whole point of the feature: the television initiates and
        holds the secret, we only vouch for it, so the buyer never types a
        username or password with a remote control.

        SECURITY: `jellyfin_user_id` decides whose account the requesting device
        gets a token for, and this runs under the admin API key. It must only
        ever come from server-held state. A caller that lets it come from the
        request is handing out admin tokens to anyone who can point a TV at the
        server — see `app/blueprints/wizard/routes.py::quick_connect`.

        Returns ``(ok, reason)`` where reason is None on success and otherwise
        one of ``expired`` (the code is unknown, mistyped or timed out),
        ``disabled`` (Quick Connect is off), ``device_limit`` (the account is
        already signed in on every device its plan allows), ``forbidden`` (the
        API key may no longer authorise on behalf of others — see the version risk in the
        Quick Connect tests) or ``error``.
        """
        if self.url is None:
            return False, "error"

        try:
            response = requests.post(
                f"{self.url.rstrip('/')}/QuickConnect/Authorize",
                params={"code": code, "userId": jellyfin_user_id},
                headers=self._quick_connect_headers(),
                timeout=QC_TIMEOUT_SECONDS,
            )
        except Exception as e:
            structlog.get_logger().error(
                f"Jellyfin: Quick Connect authorize failed: {e}"
            )
            return False, "error"

        # 404 is the expected answer for a code that was mistyped or has already
        # timed out, so it is a message to the buyer rather than a fault.
        if response.status_code == 404:
            return False, "expired"
        if response.status_code in (401, 403):
            if self._quick_connect_hit_device_limit(response, jellyfin_user_id):
                structlog.get_logger().info(
                    "Jellyfin refused a Quick Connect authorisation: the account "
                    "is already on every device its plan allows."
                )
                return False, "device_limit"
            structlog.get_logger().error(
                "Jellyfin refused a Quick Connect authorisation (HTTP %s). The API "
                "key may no longer be allowed to authorise on behalf of a user.",
                response.status_code,
            )
            return False, "forbidden"
        if response.status_code != 200:
            structlog.get_logger().error(
                "Jellyfin: unexpected Quick Connect authorize status %s",
                response.status_code,
            )
            return False, "error"

        # Jellyfin answers a bare `true`/`false`; false means it knew the code
        # but would not approve it.
        if response.text.strip().lower() != "true":
            return False, "expired"
        return True, None

    def _quick_connect_hit_device_limit(self, response, jellyfin_user_id: str) -> bool:
        """Was this 401/403 the account's device limit, not the API key?

        Jellyfin authorises a Quick Connect code by opening a session for the
        user, so a full plan answers 403 ("User is at their maximum number of
        sessions") exactly like a key that lost the right to authorise. Seen
        on 2026-12-05 with a 1-device plan already watching on the web.

        The body is the cheap signal; the live limit against the user's active
        sessions (the ones Jellyfin counts) covers a body that says nothing.
        Any doubt answers False, so a real key problem keeps its loud log.
        """
        if SESSION_LIMIT_MESSAGE in (response.text or "").lower():
            return True
        limit = self.get_max_active_sessions(jellyfin_user_id)
        if not limit:  # None = unknown, 0 = unlimited
            return False
        try:
            sessions = self.get("/Sessions").json() or []
        except Exception as e:
            structlog.get_logger().warning(f"Could not list Jellyfin sessions: {e}")
            return False
        active = [
            s
            for s in sessions
            if s.get("UserId") == jellyfin_user_id and s.get("IsActive", True)
        ]
        return len(active) >= limit

    def set_max_active_sessions(self, user_id: str, max_sessions: int) -> bool:
        """Set `MaxActiveSessions` on an EXISTING Jellyfin user.

        Upstream only ever applies this at invite redemption
        (`_apply_invitation_policy` below), which is enough for a first
        purchase but not for a renewal: a buyer moving to a higher tier already
        has an account, so the device limit has to be writable after the fact.

        Read-modify-write on the whole Policy object, mirroring enable_user /
        disable_user — Jellyfin's Policy endpoint replaces the document, so
        sending a partial one would silently reset every other permission.
        """
        try:
            raw_user = self.get(f"/Users/{user_id}").json()
            if not raw_user:
                return False

            policy = raw_user.get("Policy", {})
            policy["MaxActiveSessions"] = max_sessions

            response = self.post(f"/Users/{user_id}/Policy", json=policy)
            return response.status_code in {204, 200}
        except Exception as e:
            structlog.get_logger().error(
                f"Failed to set MaxActiveSessions on Jellyfin user: {e}"
            )
            return False

    def _get_server_users(self) -> list[User]:
        """Get all users for this server from database."""
        return User.query.filter(User.server_id == self.server_id).all()

    def _extract_jellyfin_permissions(self, jf_user: dict) -> dict[str, bool]:
        """Extract all permissions from a Jellyfin user object."""
        policy = jf_user.get("Policy", {}) or {}

        return {
            "is_admin": policy.get("IsAdministrator", False),
            "allow_downloads": policy.get("EnableContentDownloading", True),
            "allow_live_tv": policy.get("EnableLiveTvAccess", False),
            "allow_camera_upload": policy.get("AllowCameraUpload", False),
            "is_disabled": policy.get("IsDisabled", False),
        }

    def _get_user_library_access(self, jf_user: dict) -> tuple[list[str] | None, bool]:
        """Extract library access: (library_names | None, has_full_access)."""
        if (policy := jf_user.get("Policy", {}) or {}).get("EnableAllFolders", False):
            return None, True

        if not (enabled_folders := policy.get("EnabledFolders", []) or []):
            return None, True  # No restrictions = full access

        # Map library IDs to names
        library_names = [
            lib.name
            for lib_id in enabled_folders
            if (
                lib := Library.query.filter_by(
                    external_id=lib_id, server_id=self.server_id
                ).first()
            )
        ]
        return library_names, False

    def _sync_user_permissions(self, user: User, jf_user: dict) -> None:
        """Sync permissions and library access from Jellyfin to database user."""
        user.username = jf_user.get("Name", user.username)
        user.email = jf_user.get("Email", user.email)

        # Store permissions in SQL columns
        perms = self._extract_jellyfin_permissions(jf_user)
        user.is_admin = perms["is_admin"]
        user.allow_downloads = perms["allow_downloads"]
        user.allow_live_tv = perms["allow_live_tv"]
        user.allow_camera_upload = perms["allow_camera_upload"]
        # Self-heal: reflect Jellyfin's real disabled state even if it was
        # changed out-of-band (directly in Jellyfin, not through Wizarr).
        # Except on the renewal screen, where Jellyfin reports the account as
        # enabled by design: copying that would make /extend skip the restore
        # and leave a member who paid looking at "Membresía vencida".
        user.is_disabled = perms["is_disabled"] or user.restricted_policy is not None

        # Store library access
        library_names, has_full_access = self._get_user_library_access(jf_user)
        user.set_accessible_libraries(library_names if not has_full_access else None)

    def list_users(self) -> list[User]:
        """Sync users from Jellyfin to database with all permissions and library access."""
        if not self.server_id:
            return []

        try:
            raw_users = self.get("/Users").json()
        except Exception as exc:
            logging.warning("Jellyfin: failed to list users – %s", exc)
            return self._get_server_users()

        jf_users_by_id = {u["Id"]: u for u in raw_users}

        # Remove users no longer in Jellyfin, add new users
        for db_user in self._get_server_users():
            if db_user.token not in jf_users_by_id:
                db.session.delete(db_user)

        for jf_id, jf_user in jf_users_by_id.items():
            if not User.query.filter_by(token=jf_id, server_id=self.server_id).first():
                db.session.add(
                    User(
                        token=jf_id,
                        username=jf_user.get("Name", "jf-user"),
                        email="empty",
                        code="empty",
                        server_id=self.server_id,
                    )
                )

        # Sync all permissions and library access
        for user in self._get_server_users():
            if jf_user := jf_users_by_id.get(user.token):
                self._sync_user_permissions(user, jf_user)

        try:
            db.session.commit()
            logging.info(f"Synced {len(jf_users_by_id)} Jellyfin users to database")
        except Exception as e:
            logging.error(f"Failed to sync Jellyfin user metadata: {e}")
            db.session.rollback()

        return self._get_server_users()

    def _password_for_db(self, password: str) -> str:
        return password

    @staticmethod
    def _folder_name_to_id(name: str, cache: dict[str, str]) -> str | None:
        if name in cache.values():
            return name
        return cache.get(name)

    def _set_specific_folders(self, user_id: str, names: list[str]) -> None:
        log = structlog.get_logger(__name__)
        items = self.get("/Library/MediaFolders").json()["Items"]
        mapping = {item["Name"]: item["Id"] for item in items}
        # Also map IDs directly so callers may pass either a name or an Id.
        mapping.update({v: v for v in mapping.values()})

        playlist_ids = {
            item["Id"]
            for item in items
            if (item.get("CollectionType") or "").lower() == PLAYLISTS_COLLECTION_TYPE
        }

        log.debug("jellyfin._set_specific_folders", user_id=user_id, requested=names)

        folder_ids = [self._folder_name_to_id(n, mapping) for n in names]
        folder_ids = [fid for fid in folder_ids if fid]

        excluded_playlists = [fid for fid in folder_ids if fid in playlist_ids]
        folder_ids = [fid for fid in folder_ids if fid not in playlist_ids]
        if folder_ids:
            folder_ids = _with_music(folder_ids, items)

        if excluded_playlists:
            log.info(
                "jellyfin._set_specific_folders.playlists_excluded",
                user_id=user_id,
                folder_ids=excluded_playlists,
            )

        if names and not folder_ids:
            log.warning(
                "jellyfin._set_specific_folders.no_libraries_resolved",
                user_id=user_id,
                requested=names,
                playlists_excluded=len(excluded_playlists),
                hint="No grantable libraries left for this user. Either none of the "
                "requested libraries mapped to a Jellyfin folder Id (re-scan "
                "libraries on the server settings page to refresh external IDs), "
                "or every one of them was the Playlists folder, which is never "
                "granted.",
            )
            # Restrict to nothing rather than silently granting access to all libraries.
            policy_patch = {
                "EnableAllFolders": False,
                "EnabledFolders": [],
            }
        elif not folder_ids and any(_is_renewal_library(item) for item in items):
            # "All libraries", but EnableAllFolders would include the renewal
            # screen: name every library a member may have instead.
            policy_patch = {
                "EnableAllFolders": False,
                "EnabledFolders": _grantable_folder_ids(items),
            }
        else:
            policy_patch = {
                "EnableAllFolders": not folder_ids,
                "EnabledFolders": folder_ids,
            }

        log.debug(
            "jellyfin._set_specific_folders.applying",
            user_id=user_id,
            enable_all=policy_patch["EnableAllFolders"],
            folder_ids=folder_ids,
        )

        current = self.get(f"/Users/{user_id}").json()["Policy"]
        current.update(policy_patch)
        self.set_policy(user_id, current)

    # --- public sign-up ---------------------------------------------

    def _do_join(
        self,
        username: str,
        password: str,
        confirm: str,
        email: str,
        code: str,
    ) -> tuple[bool, str]:
        if not EMAIL_RE.fullmatch(email):
            return False, _l("Invalid e-mail address.")
        if not 8 <= len(password) <= 128:
            return False, "Password must be 8–128 characters."
        if password != confirm:
            return False, "Passwords do not match."

        ok, msg = is_invite_valid(code)
        if not ok:
            return False, msg

        server_id = getattr(self, "server_id", None)
        # Username compared without case, as Jellyfin does: with "juan" taken
        # it refuses "Juan" too, and an exact match here let that through to
        # create_user, whose failure reached the person as "An unexpected
        # error occurred." instead of the real reason. The email likewise, so
        # this agrees with the form's own "already has an account" hint.
        existing = User.query.filter(
            or_(
                db.func.lower(User.username) == username.lower(),
                db.func.lower(User.email) == email.lower(),
            ),
            User.server_id == server_id,
        ).first()
        if existing:
            return False, _l("User or e-mail already exists.")

        try:
            user_id = self.create_user(username, password)
            inv = Invitation.query.filter_by(code=code).first()

            if inv and inv.libraries:
                sections = [
                    lib.external_id
                    for lib in inv.libraries
                    if lib.server_id == server_id
                ]
                logging.info(
                    f"JELLYFIN: Using invitation libraries for user {username}: {sections}"
                )
            else:
                sections = [
                    lib.external_id
                    for lib in Library.query.filter_by(
                        enabled=True, server_id=server_id
                    ).all()
                ]
                logging.info(
                    f"JELLYFIN: No specific libraries, using all enabled: {sections}"
                )

            self._set_specific_folders(user_id, sections)

            # Use universal columns
            allow_downloads = bool(getattr(inv, "allow_downloads", False))
            allow_live_tv = bool(getattr(inv, "allow_live_tv", False))

            if server_id:
                from app.models import MediaServer

                current_server = db.session.get(MediaServer, server_id)
                if current_server:
                    if not allow_downloads:
                        allow_downloads = bool(
                            getattr(current_server, "allow_downloads", False)
                        )
                    if not allow_live_tv:
                        allow_live_tv = bool(
                            getattr(current_server, "allow_live_tv", False)
                        )

            # Jellyfin transcoding playback toggles (invitation-level, default ON)
            allow_transcode_audio = bool(getattr(inv, "allow_transcode_audio", False))
            allow_transcode_video = bool(getattr(inv, "allow_transcode_video", False))

            current_policy = self.get(f"/Users/{user_id}").json().get("Policy", {})
            current_policy["EnableContentDownloading"] = allow_downloads
            current_policy["EnableLiveTvAccess"] = allow_live_tv
            current_policy["EnableAudioPlaybackTranscoding"] = allow_transcode_audio
            current_policy["EnableVideoPlaybackTranscoding"] = allow_transcode_video
            current_policy["LoginAttemptsBeforeLockout"] = LOGIN_ATTEMPTS_BEFORE_LOCKOUT

            # Apply Jellyfin max active sessions setting
            max_sessions = getattr(inv, "max_active_sessions", None)
            if max_sessions is not None:
                current_policy["MaxActiveSessions"] = max_sessions

            self.set_policy(user_id, current_policy)

            # The Home screen layout is deliberately left alone. Sauron used to
            # blank it here, which cost the Roku app every row it had to draw.
            # An account with no homesection keys gets each client's defaults.

            from app.services.expiry import calculate_user_expiry

            expires = (
                calculate_user_expiry(inv, getattr(self, "server_id", None))
                if inv
                else None
            )

            self._create_user_with_identity_linking(
                {
                    "username": username,
                    "email": email,
                    "token": user_id,
                    "code": code,
                    "expires": expires,
                    "server_id": server_id,
                }
            )
            db.session.commit()

            return True, ""

        except Exception:
            logging.error("Jellyfin join error", exc_info=True)
            db.session.rollback()
            return False, "An unexpected error occurred."

    def _get_artwork_urls(
        self, item_id: str, media_type: str = "", series_id: str | None = None
    ) -> dict[str, str | None]:
        if not item_id:
            return {
                "artwork_url": None,
                "fallback_artwork_url": None,
                "thumbnail_url": None,
            }

        poster_item_id = (
            series_id if (media_type == "episode" and series_id) else item_id
        )

        # Use direct Jellyfin image endpoints instead of fetching remote metadata
        # This avoids slow RemoteImages API calls that often timeout
        base_params = f"?api_key={self.token}" if self.token else ""

        # Primary artwork for the item (poster)
        artwork_url = f"{self.url}/Items/{poster_item_id}/Images/Primary{base_params}"
        fallback_artwork_url = artwork_url

        # For episodes/series, also try to get a backdrop image as thumbnail
        # But use Primary as fallback to avoid another potentially slow call
        thumbnail_url = (
            f"{self.url}/Items/{poster_item_id}/Images/Backdrop{base_params}"
        )

        return {
            "artwork_url": artwork_url,
            "fallback_artwork_url": fallback_artwork_url,
            "thumbnail_url": thumbnail_url,
        }

    def get_movie_posters(self, limit: int = 10) -> list[str]:
        """Get movie poster URLs for background display."""
        poster_urls = []
        try:
            # Get recent movies from all libraries
            response = self.get(
                "/Items",
                params={
                    "IncludeItemTypes": "Movie",
                    "SortBy": "DateCreated",
                    "SortOrder": "Descending",
                    "Limit": limit * 2,  # Get more than needed as fallback
                    "Fields": "PrimaryImageAspectRatio",
                    "HasPrimaryImage": True,
                },
            ).json()

            if response.get("Items"):
                for item in response["Items"]:
                    if len(poster_urls) >= limit:
                        break

                    item_id = item.get("Id")
                    if item_id:
                        # Build poster URL
                        poster_url = f"{self.url}/Items/{item_id}/Images/Primary"
                        if self.token:
                            poster_url += f"?api_key={self.token}"
                        poster_urls.append(poster_url)

        except Exception as e:
            import logging

            logging.warning(f"Failed to fetch movie posters from Jellyfin: {e}")

        return poster_urls[:limit]

    def now_playing(self) -> list[dict]:
        try:
            sessions = self.get("/Sessions").json()
            now_playing_sessions = []

            for session in sessions:
                if session.get("NowPlayingItem") is None:
                    continue

                now_playing_item = session["NowPlayingItem"]
                play_state = session.get("PlayState", {})

                progress = 0.0
                if play_state.get("PositionTicks") and now_playing_item.get(
                    "RunTimeTicks"
                ):
                    progress = max(
                        0.0,
                        min(
                            1.0,
                            play_state["PositionTicks"]
                            / now_playing_item["RunTimeTicks"],
                        ),
                    )

                media_type = now_playing_item.get("Type", "unknown").lower()

                # Extract series info for episodes (both for formatting and separate fields)
                series_name = None
                season_num = None
                episode_num = None
                media_title = now_playing_item.get("Name", "Unknown")

                if media_type == "episode":
                    series_name = now_playing_item.get("SeriesName")
                    season_num = now_playing_item.get("ParentIndexNumber")
                    episode_num = now_playing_item.get("IndexNumber")

                    # Format title for display
                    if series_name:
                        media_title = f"{series_name}"
                        if season_num and episode_num:
                            media_title += f" S{season_num:02d}E{episode_num:02d}"
                        media_title += f" - {now_playing_item.get('Name', '')}"

                state = "stopped"
                if play_state.get("IsPaused"):
                    state = "paused"
                elif play_state.get("PositionTicks") is not None:
                    state = "playing"

                # Extract user and session info
                user_info = session.get("UserName", "Unknown User")
                user_id = session.get("UserId")
                session_id = session.get("Id", "")

                # Extract device and platform info
                ip_address = session.get("RemoteEndPoint")
                platform = session.get("DeviceType")
                player_version = session.get("ApplicationVersion")

                item_id = now_playing_item.get("Id")
                series_id = now_playing_item.get("SeriesId")
                artwork_info = self._get_artwork_urls(item_id, media_type, series_id)

                transcoding_info: dict[str, Any] = {
                    "is_transcoding": False,
                    "video_codec": None,
                    "audio_codec": None,
                    "container": None,
                    "video_resolution": None,
                    "transcoding_speed": None,
                    "direct_play": True,
                }

                if session.get("TranscodingInfo"):
                    transcode_info = session["TranscodingInfo"]
                    transcoding_info["is_transcoding"] = True
                    transcoding_info["direct_play"] = False
                    transcoding_info["video_codec"] = transcode_info.get("VideoCodec")
                    transcoding_info["audio_codec"] = transcode_info.get("AudioCodec")
                    transcoding_info["container"] = transcode_info.get("Container")
                    transcoding_info["transcoding_speed"] = transcode_info.get(
                        "TranscodingFramerate"
                    )

                if session.get("PlayMethod"):
                    play_method = session["PlayMethod"]
                    if play_method == "DirectPlay":
                        transcoding_info["direct_play"] = True
                        transcoding_info["is_transcoding"] = False
                    elif play_method in ["DirectStream", "Transcode"]:
                        transcoding_info["direct_play"] = False
                        if play_method == "Transcode":
                            transcoding_info["is_transcoding"] = True

                if now_playing_item.get("MediaStreams"):
                    for stream in now_playing_item["MediaStreams"]:
                        if (
                            stream.get("Type") == "Video"
                            and not transcoding_info["video_codec"]
                        ):
                            transcoding_info["video_codec"] = stream.get("Codec")
                            transcoding_info["video_resolution"] = (
                                stream.get("DisplayTitle")
                                or f"{stream.get('Width', '?')}x{stream.get('Height', '?')}"
                            )
                        elif (
                            stream.get("Type") == "Audio"
                            and not transcoding_info["audio_codec"]
                        ):
                            transcoding_info["audio_codec"] = stream.get("Codec")

                if not transcoding_info["container"]:
                    transcoding_info["container"] = now_playing_item.get("Container")

                session_info = {
                    # Required fields
                    "user_name": user_info,
                    "media_title": media_title,
                    "session_id": session_id,
                    # User info
                    "user_id": user_id,
                    # Media info
                    "media_type": media_type,
                    "media_id": item_id,
                    "series_name": series_name,
                    "season_number": season_num,
                    "episode_number": episode_num,
                    # Playback info
                    "progress": progress,
                    "state": state,
                    "position_ms": play_state.get("PositionTicks", 0) // 10000,
                    "duration_ms": now_playing_item.get("RunTimeTicks", 0) // 10000,
                    # Device info
                    "client": session.get("Client", ""),
                    "device_name": session.get("DeviceName", ""),
                    "ip_address": ip_address,
                    "platform": platform,
                    "player_version": player_version,
                    # Artwork
                    "artwork_url": artwork_info["artwork_url"],
                    "fallback_artwork_url": artwork_info["fallback_artwork_url"],
                    "thumbnail_url": artwork_info["thumbnail_url"],
                    # Transcoding
                    "transcoding_info": transcoding_info,
                    # Metadata
                    "metadata": {
                        "jellyfin_session_id": session_id,
                        "jellyfin_item_id": item_id,
                        "jellyfin_series_id": series_id,
                        "play_method": session.get("PlayMethod"),
                    },
                }

                now_playing_sessions.append(session_info)

            return now_playing_sessions

        except Exception as e:
            logging.error(f"Failed to get now playing from Jellyfin: {e}")
            return []

    def send_message(
        self,
        session_id: str,
        text: str,
        header: str = "",
        timeout_ms: int = 5000,
    ) -> bool:
        """Send an on-screen message to a Jellyfin playback session.

        Uses the ``POST /Sessions/{id}/Message`` command, which surfaces a
        toast/dialog inside the user's active client while they are watching.

        Returns:
            bool: True if Jellyfin accepted the command, False otherwise.
        """
        if not session_id or not text:
            return False

        payload = {
            "Header": header or "",
            "Text": text,
            "TimeoutMs": timeout_ms,
        }
        try:
            self.post(f"/Sessions/{session_id}/Message", json=payload)
            return True
        except Exception as e:
            logging.error(
                f"Failed to send message to Jellyfin session {session_id}: {e}"
            )
            return False

    def create_moonbase_message(
        self,
        *,
        title: str,
        body: str,
        target_user_id: str,
        end_utc: datetime.datetime,
        delivery: str,
        color: str,
        action_label: str | None = None,
        action_url: str | None = None,
    ) -> str:
        """Post a Moonbase server message that only ``target_user_id`` can see.

        Always ``Audience: "users"`` with a single target — this never sends a
        message to everyone. ``StartUtc`` stays empty, which Moonbase reads as
        "show right away". No ``Id`` is sent: Moonbase treats an Id it already
        has as an edit, and an edit sends no push.

        Args:
            end_utc: Timezone-aware; Moonbase stops showing the message then and
                prunes it on a later save.

        Returns:
            str: The Id Moonbase assigned, needed to delete the message later.

        Raises:
            ValueError: No target, text over Moonbase's caps, or no Id back.
            requests.HTTPError: Moonbase refused the message.
        """
        if not target_user_id:
            raise ValueError("A Moonbase message needs a target user")

        title = _xml_safe(title)
        body = _xml_safe(body)
        if (
            _utf16_len(title) > MOONBASE_TITLE_MAX
            or _utf16_len(body) > MOONBASE_BODY_MAX
        ):
            raise ValueError("Moonbase message text is over the plugin's length caps")

        payload = {
            "Title": title,
            "Body": body,
            "Color": color,
            "Delivery": delivery,
            "ActionLabel": _xml_safe(action_label) if action_label else None,
            "ActionUrl": _xml_safe(action_url) if action_url else None,
            "StartUtc": None,
            "EndUtc": end_utc.astimezone(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "Audience": "users",
            "TargetUserIds": [target_user_id],
        }
        response = self.post(MOONBASE_MESSAGES_PATH, json=payload)
        item = response.json().get("item") or {}
        message_id = item.get("Id") or item.get("id")
        if not message_id:
            raise ValueError("Moonbase saved the message but returned no Id")
        return message_id

    def delete_moonbase_message(self, message_id: str) -> None:
        """Delete a Moonbase server message.

        A message that is already gone counts as deleted: Moonbase prunes
        messages past their end date by itself.

        Raises:
            ValueError: ``message_id`` is not a single path segment.
            requests.HTTPError: Moonbase refused for any reason other than 404.
        """
        if not message_id or not _MOONBASE_MESSAGE_ID.fullmatch(message_id):
            raise ValueError(f"Not a Moonbase message id: {message_id!r}")
        try:
            self.delete(f"{MOONBASE_MESSAGES_PATH}/{message_id}")
        except requests.HTTPError as exc:
            if exc.response is None or exc.response.status_code != 404:
                raise

    def get_recent_items(
        self, library_id: str | None = None, limit: int = 10
    ) -> list[dict]:
        """Get recently added items from Jellyfin server."""
        try:
            # Use the regular Items endpoint with proper sorting for recently added content
            # Only include items that have proper vertical poster images (exclude Episodes which use horizontal thumbnails)
            params = {
                "SortBy": "DateCreated",
                "SortOrder": "Descending",
                "Limit": limit * 2,  # Request more items since we'll filter some out
                "Fields": "Overview,Genres,DateCreated,ProductionYear",
                "ImageTypeLimit": 1,
                "EnableImageTypes": "Primary",
                "Recursive": True,
                "IncludeItemTypes": "Movie,Series,MusicAlbum",  # Only types with vertical posters
            }

            if library_id:
                params["ParentId"] = library_id

            response = self.get("/Items", params=params)
            response_data = response.json()

            if not isinstance(response_data, dict) or "Items" not in response_data:
                return []

            items = []
            for item in response_data["Items"]:
                # Stop if we've reached the limit
                if len(items) >= limit:
                    break

                # Only show items that have actual poster images (Primary for movies/series)
                thumb_url = None
                image_tags = item.get("ImageTags", {})

                # Use Primary image for vertical posters
                if image_tags.get("Primary"):
                    thumb_url = f"{self.url}/Items/{item['Id']}/Images/Primary?maxHeight=400&quality=90"
                    if self.token:
                        thumb_url += f"&api_key={self.token}"

                if thumb_url:
                    # Generate secure proxy URL with opaque token
                    thumb_url = self.generate_image_proxy_url(thumb_url)

                    # Only add items that have images
                    items.append(
                        {
                            "title": item.get("Name", "Unknown"),
                            "year": item.get("ProductionYear"),
                            "thumb": thumb_url,
                            "type": item.get("Type", "").lower(),
                            "added_at": item.get("DateCreated"),
                        }
                    )

            return items

        except Exception:
            return []

    def statistics(self):
        try:
            stats = {
                "library_stats": {},
                "user_stats": {},
                "server_stats": {},
                "content_stats": {},
            }

            sessions = self.get("/Sessions").json()
            active_sessions = [s for s in sessions if s.get("NowPlayingItem")]
            transcoding_sessions = [s for s in sessions if s.get("TranscodingInfo")]

            try:
                users = self.get("/Users").json()
                stats["user_stats"] = {
                    "total_users": len(users),
                    "active_sessions": len(active_sessions),
                }
            except Exception as e:
                logging.error(f"Failed to get Jellyfin user stats: {e}")
                stats["user_stats"] = {"total_users": 0, "active_sessions": 0}

            try:
                system_info = self.get("/System/Info").json()
                stats["server_stats"] = {
                    "version": system_info.get("Version", "Unknown"),
                    "transcoding_sessions": len(transcoding_sessions),
                }
            except Exception as e:
                logging.error(f"Failed to get Jellyfin server stats: {e}")
                stats["server_stats"] = {}

            return stats

        except Exception as e:
            logging.error(f"Failed to get Jellyfin statistics: {e}")
            return {
                "library_stats": {},
                "user_stats": {},
                "server_stats": {},
                "content_stats": {},
                "error": str(e),
            }

    def get_user_count(self) -> int:
        """Get lightweight user count from database without triggering sync."""
        try:
            # Count existing users in database for this server instead of API call
            from app.models import MediaServer, User

            if hasattr(self, "server_id") and self.server_id:
                count = User.query.filter_by(server_id=self.server_id).count()
            else:
                # Fallback for legacy settings: find MediaServer for this server type
                server_type = getattr(self, "_server_type", "jellyfin")
                servers = MediaServer.query.filter_by(server_type=server_type).all()
                if servers:
                    server_ids = [s.id for s in servers]
                    count = User.query.filter(User.server_id.in_(server_ids)).count()
                else:
                    # Ultimate fallback: API call
                    try:
                        users = self.get("/Users").json()
                        count = len(users) if isinstance(users, list) else 0
                    except Exception as api_error:
                        logging.warning(
                            f"{self.__class__.__name__} API fallback failed: {api_error}"
                        )
                        count = 0
            return count
        except Exception as e:
            logging.error(
                f"Failed to get {self.__class__.__name__} user count from database: {e}"
            )
            return 0

    def get_server_info(self) -> dict:
        """Get lightweight server information without triggering user sync."""
        try:
            # Get basic server info and session counts without calling list_users()
            sessions = []
            transcoding_sessions = []

            try:
                sessions = self.get("/Sessions").json()
                active_sessions = [s for s in sessions if s.get("NowPlayingItem")]
                transcoding_sessions = [s for s in sessions if s.get("TranscodingInfo")]
            except Exception as e:
                logging.warning(
                    f"Failed to get {self.__class__.__name__} session info: {e}"
                )
                active_sessions = []
                transcoding_sessions = []

            try:
                system_info = self.get("/System/Info").json()
                version = system_info.get("Version", "Unknown")
            except Exception as e:
                logging.warning(
                    f"Failed to get {self.__class__.__name__} system info: {e}"
                )
                version = "Unknown"

            return {
                "version": version,
                "transcoding_sessions": len(transcoding_sessions),
                "active_sessions": len(active_sessions),
            }
        except Exception as e:
            logging.error(f"Failed to get {self.__class__.__name__} server info: {e}")
            return {
                "version": "Unknown",
                "transcoding_sessions": 0,
                "active_sessions": 0,
            }

    def get_readonly_statistics(self) -> dict:
        """Get lightweight statistics without triggering user synchronization."""
        try:
            user_count = self.get_user_count()
            server_info = self.get_server_info()

            return {
                "user_stats": {
                    "total_users": user_count,
                    "active_sessions": server_info.get("active_sessions", 0),
                },
                "server_stats": {
                    "version": server_info.get("version", "Unknown"),
                    "transcoding_sessions": server_info.get("transcoding_sessions", 0),
                },
                "library_stats": {},  # Minimal for health cards
                "content_stats": {},  # Minimal for health cards
            }
        except Exception as e:
            logging.error(
                f"Failed to get {self.__class__.__name__} readonly statistics: {e}"
            )
            return {
                "user_stats": {"total_users": 0, "active_sessions": 0},
                "server_stats": {"version": "Unknown", "transcoding_sessions": 0},
                "library_stats": {},
                "content_stats": {},
                "error": str(e),
            }


# ─── Admin-side helpers – mirror the Plex API we already exposed ──────────
