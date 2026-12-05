"""Quick Connect refused because the account is already on all its devices.

Incident 2026-12-05 (Havg1908): a 1-device plan, already watching in Moonfin
Web, tried "Sincronizar" for another screen. Jellyfin refused every
`/QuickConnect/Authorize` ("Current/Max sessions for user: 1/1"), sauron read
that 403 as "the API key may no longer authorise" and showed the generic red
"try once more". She did, ten times, and tripped the store's
"Sincronización trabada" alert.

The plan limit is what is being sold, so the fix is a message that says so,
not a seat: unlike the credential check, a Quick Connect device keeps its token.
"""

import pytest

from app.extensions import db
from app.models import MediaServer, User
from app.services.expiry import RENEWAL_URL
from app.services.media.jellyfin import JellyfinClient
from app.services.wizard_identity import WIZARD_USER_IDS_KEY


class _Response:
    def __init__(self, status_code=200, text="true", payload=None):
        self.status_code = status_code
        self.text = text
        self._payload = payload

    def json(self):
        return self._payload


def _stub_authorize(monkeypatch, response):
    def fake_post(url, params=None, headers=None, timeout=None):
        return response

    monkeypatch.setattr(
        "app.services.media.jellyfin.requests.post", fake_post, raising=True
    )


def _bare_client(lookups=None, fail=False):
    """A client whose admin GETs answer from *lookups* (path → payload)."""
    client = object.__new__(JellyfinClient)
    client.url = "http://jelly.local"
    client.token = "admin-api-key"

    def fake_get(path, **kwargs):
        if fail:
            raise OSError("jellyfin unreachable")
        return _Response(payload=(lookups or {})[path])

    client.get = fake_get
    return client


def _lookups(limit, sessions):
    return {
        "/Users/jf-user": {"Policy": {"MaxActiveSessions": limit}},
        "/Sessions": sessions,
    }


_WEB = {"UserId": "jf-user", "DeviceName": "Moonfin for Web", "IsActive": True}
_OTHER_USER = {"UserId": "someone-else", "IsActive": True}


# ── Client mapping ──────────────────────────────────────────────────────────


def test_jellyfin_session_limit_message_is_a_device_limit(monkeypatch):
    _stub_authorize(
        monkeypatch,
        _Response(403, "User is at their maximum number of sessions."),
    )

    result = _bare_client(fail=True).authorize_quick_connect("734108", "jf-user")

    assert result == (False, "device_limit")


@pytest.mark.parametrize("status", [401, 403])
def test_account_full_of_live_sessions_is_a_device_limit(monkeypatch, status):
    """What production actually sends: measured on tv.neexy.net 2026-12-05
    with a throwaway 1-device account, Quick Connect on a full plan answers
    403 "Error processing request." — no hint of the limit in the body. Only
    the live policy and sessions tell it apart from a key problem."""
    _stub_authorize(monkeypatch, _Response(status, "Error processing request."))
    client = _bare_client(_lookups(1, [_WEB, _OTHER_USER]))

    assert client.authorize_quick_connect("734108", "jf-user") == (
        False,
        "device_limit",
    )


@pytest.mark.parametrize(
    ("limit", "sessions"),
    [
        (0, [_WEB, _WEB]),  # 0 = unlimited: the limit cannot be the cause
        (2, [_WEB]),  # a free seat left
        (1, [_OTHER_USER]),  # someone else's session does not count
        (1, [{**_WEB, "IsActive": False}]),  # Jellyfin does not count idle ones
    ],
)
def test_refusal_with_a_free_seat_stays_forbidden(monkeypatch, limit, sessions):
    """Otherwise the canary for a Jellyfin that withdrew the admin key's
    right to authorise would be hidden behind a wrong message."""
    _stub_authorize(monkeypatch, _Response(403, ""))
    client = _bare_client(_lookups(limit, sessions))

    assert client.authorize_quick_connect("734108", "jf-user") == (
        False,
        "forbidden",
    )


def test_refusal_stays_forbidden_when_the_seat_lookup_fails(monkeypatch):
    _stub_authorize(monkeypatch, _Response(403, ""))

    result = _bare_client(fail=True).authorize_quick_connect("734108", "jf-user")

    assert result == (False, "forbidden")


# ── What the buyer sees ─────────────────────────────────────────────────────


@pytest.fixture
def provisioned_user(session):
    server = MediaServer(
        name="Neexy",
        server_type="jellyfin",
        url="http://jelly.local",
        external_url="https://tv.example.net",
        api_key="admin-api-key",
    )
    db.session.add(server)
    db.session.commit()
    user = User(token="jf-user", username="buyer", code="INVITE1", server_id=server.id)
    db.session.add(user)
    db.session.commit()
    return user


def _post_code(client, user, monkeypatch, limit):
    monkeypatch.setattr(
        JellyfinClient,
        "authorize_quick_connect",
        lambda self, code, uid: (False, "device_limit"),
    )
    monkeypatch.setattr(
        JellyfinClient, "get_max_active_sessions", lambda self, uid: limit
    )
    with client.session_transaction() as sess:
        sess["wizard_access"] = "INVITE1"
        sess[WIZARD_USER_IDS_KEY] = {str(user.server_id): user.id}
    return client.post("/wizard/quick-connect", data={"code": "734108"})


def test_device_limit_tells_the_buyer_their_plan_is_full(
    client, provisioned_user, monkeypatch
):
    response = _post_code(client, provisioned_user, monkeypatch, limit=1)
    body = response.data.decode()

    assert response.status_code == 200
    assert "Cierra sesi\u00f3n en otro dispositivo para conectar este" in body
    assert "Tu plan es de 1 dispositivo a la vez" in body
    assert "pide un código nuevo en este dispositivo" in body
    assert RENEWAL_URL.replace("&", "&amp;") in body
    # Not the generic "try once more", which is what kept her retrying.
    assert "No pudimos conectar tu dispositivo" not in body
    assert "Try once more" not in body
    assert "Sign out on another device" not in body


def test_device_limit_counts_in_plural(client, provisioned_user, monkeypatch):
    body = _post_code(client, provisioned_user, monkeypatch, limit=4).data.decode()

    assert "Tu plan es de 4 dispositivos a la vez" in body


def test_device_limit_without_a_known_limit_still_explains(
    client, provisioned_user, monkeypatch
):
    body = _post_code(client, provisioned_user, monkeypatch, limit=None).data.decode()

    assert "Cierra sesi\u00f3n en otro dispositivo para conectar este" in body
    assert "Tu plan es de" not in body
