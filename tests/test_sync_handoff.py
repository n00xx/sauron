"""Sincronizar: a member who proved their password on the storefront gets a
Quick Connect session here, without an invitation.

The storefront (neexy) verifies username + password, then asks this API for a
one-time handoff token bound to that account. The browser carries the token to
``/sync/<token>``, which spends it and records the account in the session; from
then on the existing Quick Connect route authorises against it.

The load-bearing tests are the ones about WHO gets authorised:
``test_quick_connect_uses_the_handed_off_account_not_the_body`` and the
single-use / expiry tests. A token that works twice, or a session that names an
account the request chose, hands somebody else's library to a stranger's TV.
"""

import datetime
import hashlib

import pytest

from app.extensions import db
from app.models import AdminAccount, ApiKey, MediaServer, SyncHandoff, User
from app.services import sync_handoff as handoff_service
from app.services.wizard_identity import SYNC_USER_KEY, WIZARD_USER_IDS_KEY

RAW_API_KEY = "sync-test-api-key"


class _Response:
    def __init__(self, status_code=200, text="true"):
        self.status_code = status_code
        self.text = text


@pytest.fixture
def api_key(session):
    admin = AdminAccount(username="syncadmin")
    admin.set_password("irrelevant-password")
    db.session.add(admin)
    db.session.commit()
    db.session.add(
        ApiKey(
            name="neexy",
            key_hash=hashlib.sha256(RAW_API_KEY.encode()).hexdigest(),
            created_by_id=admin.id,
            is_active=True,
        )
    )
    db.session.commit()
    return RAW_API_KEY


@pytest.fixture
def jellyfin_server(session):
    server = MediaServer(
        name="Neexy",
        server_type="jellyfin",
        url="http://jelly.local",
        external_url="https://tv.example.net",
        api_key="admin-api-key",
    )
    db.session.add(server)
    db.session.commit()
    return server


def _member(server, *, username="member1", disabled=False, expires=None):
    user = User(
        token=f"jf-{username}",  # the Jellyfin user id
        username=username,
        code="INVITE1",
        server_id=server.id,
        is_disabled=disabled,
        expires=expires,
    )
    db.session.add(user)
    db.session.commit()
    return user


@pytest.fixture
def member(jellyfin_server):
    future = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    return _member(jellyfin_server, expires=future + datetime.timedelta(days=20))


@pytest.fixture(autouse=True)
def _clean_handoffs(app):
    with app.app_context():
        db.session.query(SyncHandoff).delete()
        db.session.commit()
    yield
    with app.app_context():
        db.session.rollback()
        db.session.query(SyncHandoff).delete()
        db.session.commit()


@pytest.fixture
def jellyfin_calls(monkeypatch):
    """Record every Quick Connect authorisation instead of sending it."""
    sent = []

    def fake_post(url, params=None, headers=None, timeout=None):
        sent.append({"url": url, "params": params})
        return _Response()

    monkeypatch.setattr(
        "app.services.media.jellyfin.requests.post", fake_post, raising=True
    )
    monkeypatch.setattr(
        "app.services.media.jellyfin.JellyfinClient.quick_connect_enabled",
        lambda self: True,
    )
    return sent


def _mint(client, user_id, key=RAW_API_KEY):
    return client.post(
        f"/api/users/{user_id}/sync-handoff",
        headers={"X-API-Key": key},
    )


def _token_from(response) -> str:
    path = response.get_json()["path"]
    assert path.startswith("/sync/")
    return path.removeprefix("/sync/")


# ── API: minting a handoff ──────────────────────────────────────────────────


def test_mint_requires_the_api_key(client, member):
    response = client.post(f"/api/users/{member.id}/sync-handoff")
    assert response.status_code == 401
    assert db.session.query(SyncHandoff).count() == 0


def test_mint_unknown_user_is_404(client, api_key):
    assert _mint(client, 999999).status_code == 404


def test_mint_returns_a_path_and_stores_only_a_hash(client, api_key, member):
    response = _mint(client, member.id)

    assert response.status_code == 200
    body = response.get_json()
    token = _token_from(response)
    assert body["expires_in"] == handoff_service.HANDOFF_TTL_SECONDS

    row = db.session.query(SyncHandoff).one()
    assert row.user_id == member.id
    assert row.token_hash == hashlib.sha256(token.encode()).hexdigest()
    assert token not in row.token_hash
    assert row.used_at is None


@pytest.mark.parametrize(
    "state",
    ["disabled", "expired"],
)
def test_mint_refuses_an_inactive_membership(client, api_key, jellyfin_server, state):
    """Sincronizar is for active members. verify-credentials happily answers
    valid=true for a lapsed account (renewal needs that), so THIS is where an
    inactive one has to be stopped."""
    past = datetime.datetime.now(datetime.UTC).replace(
        tzinfo=None
    ) - datetime.timedelta(days=1)
    user = _member(
        jellyfin_server,
        disabled=(state == "disabled"),
        expires=past if state == "expired" else None,
    )

    response = _mint(client, user.id)

    assert response.status_code == 409
    assert response.get_json()["reason"] == "inactive"
    assert db.session.query(SyncHandoff).count() == 0


def test_mint_refuses_a_non_jellyfin_account(client, api_key, session):
    server = MediaServer(
        name="Plex", server_type="plex", url="http://plex", api_key="k"
    )
    db.session.add(server)
    db.session.commit()
    user = _member(server, username="plexuser")

    response = _mint(client, user.id)

    assert response.status_code == 409
    assert response.get_json()["reason"] == "unsupported"


def test_a_never_expiring_member_is_active(client, api_key, jellyfin_server):
    user = _member(jellyfin_server, username="lifetime1", expires=None)
    assert _mint(client, user.id).status_code == 200


# ── /sync/<token>: spending a handoff ───────────────────────────────────────


def test_spending_the_token_opens_a_sync_session(client, api_key, member):
    token = _token_from(_mint(client, member.id))

    response = client.get(f"/sync/{token}")

    assert response.status_code == 302
    assert response.headers["Location"].endswith("/sync")
    # The token must not survive in the address bar or leak through Referer.
    assert response.headers.get("Referrer-Policy") == "no-referrer"
    with client.session_transaction() as sess:
        assert sess[SYNC_USER_KEY]["user_id"] == member.id
    assert db.session.query(SyncHandoff).one().used_at is not None


def test_a_token_works_only_once(client, api_key, member, app):
    token = _token_from(_mint(client, member.id))
    client.get(f"/sync/{token}")

    stranger = app.test_client()
    response = stranger.get(f"/sync/{token}")

    assert response.status_code == 410
    with stranger.session_transaction() as sess:
        assert SYNC_USER_KEY not in sess


def test_an_expired_token_is_refused(client, api_key, member, monkeypatch):
    token = _token_from(_mint(client, member.id))
    later = datetime.datetime.now(datetime.UTC) + datetime.timedelta(
        seconds=handoff_service.HANDOFF_TTL_SECONDS + 1
    )
    monkeypatch.setattr(handoff_service, "_utcnow", lambda: later.replace(tzinfo=None))

    response = client.get(f"/sync/{token}")

    assert response.status_code == 410
    with client.session_transaction() as sess:
        assert SYNC_USER_KEY not in sess


@pytest.mark.parametrize("token", ["x", "a" * 200, "not a token!", "../../etc"])
def test_malformed_tokens_are_refused(client, token):
    response = client.get(f"/sync/{token}")
    assert response.status_code in (404, 410)
    with client.session_transaction() as sess:
        assert SYNC_USER_KEY not in sess


def test_a_token_for_a_member_who_lapsed_meanwhile_is_refused(client, api_key, member):
    token = _token_from(_mint(client, member.id))
    member.is_disabled = True
    db.session.commit()

    response = client.get(f"/sync/{token}")

    assert response.status_code == 410
    with client.session_transaction() as sess:
        assert SYNC_USER_KEY not in sess


# ── /sync: the device picker ────────────────────────────────────────────────


def test_sync_page_without_a_session_sends_back_to_the_storefront(client):
    response = client.get("/sync")

    assert response.status_code == 403
    html = response.get_data(as_text=True)
    assert handoff_service.SYNC_RETRY_URL in html
    assert 'data-path="tv"' not in html


def test_sync_page_shows_the_quick_connect_picker(
    client, api_key, member, jellyfin_calls
):
    token = _token_from(_mint(client, member.id))
    response = client.get(f"/sync/{token}", follow_redirects=True)

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'data-path="tv"' in html
    assert 'data-path="other"' in html
    assert 'data-path="browser"' in html
    assert "/wizard/quick-connect" in html
    assert member.username in html


def test_sync_page_is_spanish(client, api_key, member, jellyfin_calls):
    token = _token_from(_mint(client, member.id))
    html = client.get(f"/sync/{token}", follow_redirects=True).get_data(as_text=True)
    assert "Conecta otro dispositivo" in html


# ── Quick Connect through a sync session ────────────────────────────────────


def test_quick_connect_uses_the_handed_off_account_not_the_body(
    client, api_key, member, jellyfin_calls
):
    token = _token_from(_mint(client, member.id))
    client.get(f"/sync/{token}")

    response = client.post(
        "/wizard/quick-connect",
        data={"code": "123456", "userId": "administrator-guid"},
    )

    assert response.status_code == 200
    assert len(jellyfin_calls) == 1
    assert jellyfin_calls[0]["params"]["userId"] == member.token
    assert "administrator-guid" not in str(jellyfin_calls[0])


def test_one_sync_session_connects_several_devices(
    client, api_key, member, jellyfin_calls
):
    token = _token_from(_mint(client, member.id))
    client.get(f"/sync/{token}")

    for code in ("111111", "222222", "333333"):
        assert (
            client.post("/wizard/quick-connect", data={"code": code}).status_code == 200
        )

    assert len(jellyfin_calls) == 3


def test_an_expired_sync_session_cannot_connect(
    client, api_key, member, jellyfin_calls
):
    with client.session_transaction() as sess:
        sess[SYNC_USER_KEY] = {"user_id": member.id, "exp": 1}

    response = client.post("/wizard/quick-connect", data={"code": "123456"})

    assert response.status_code in (302, 403)
    assert jellyfin_calls == []


def test_a_member_who_lapses_mid_session_cannot_connect(
    client, api_key, member, jellyfin_calls
):
    token = _token_from(_mint(client, member.id))
    client.get(f"/sync/{token}")
    member.is_disabled = True
    db.session.commit()

    response = client.post("/wizard/quick-connect", data={"code": "123456"})

    assert response.status_code == 403
    assert jellyfin_calls == []


def test_a_sync_session_does_not_open_the_rest_of_the_wizard(client, api_key, member):
    """The session grants Quick Connect and nothing else: no invitation was
    redeemed, so the onboarding steps stay closed."""
    token = _token_from(_mint(client, member.id))
    client.get(f"/sync/{token}")

    response = client.get("/wizard/post-wizard")

    assert response.status_code == 302


def test_sync_pages_are_forced_to_spanish():
    from app.extensions import _SPANISH_GUEST_ENDPOINTS

    assert "public.sync_start" in _SPANISH_GUEST_ENDPOINTS
    assert "public.sync_page" in _SPANISH_GUEST_ENDPOINTS


# ── Regressions found in review ─────────────────────────────────────────────


def test_keyless_requests_cannot_spend_a_members_mint_allowance(
    client, api_key, member
):
    """The limiter runs before @require_api_key. Without deduct_when, anyone
    could burn every member's hourly allowance with keyless POSTs to small
    sequential ids, locking them all out of Sincronizar."""
    from app.extensions import limiter

    limiter.enabled = True
    try:
        limiter.reset()
        for _ in range(25):
            assert (
                client.post(f"/api/users/{member.id}/sync-handoff").status_code == 401
            )
        assert _mint(client, member.id).status_code == 200
    finally:
        limiter.reset()
        limiter.enabled = False


def test_an_expired_sync_session_never_falls_back_to_the_wizard_account(
    client, api_key, jellyfin_server, member, jellyfin_calls
):
    """A shared phone: someone once redeemed an invitation in this browser
    (wizard account A), later someone else synced (member B). Once B's sync
    session runs out, B's TV code must NOT be authorised against A."""
    other = _member(jellyfin_server, username="previousbuyer")
    with client.session_transaction() as sess:
        sess[WIZARD_USER_IDS_KEY] = {str(jellyfin_server.id): other.id}
        sess[SYNC_USER_KEY] = {"user_id": member.id, "exp": 1}

    response = client.post("/wizard/quick-connect", data={"code": "123456"})

    assert response.status_code == 403
    assert jellyfin_calls == []
    assert handoff_service.SYNC_RETRY_URL in response.get_data(as_text=True)
