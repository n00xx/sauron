"""
The Jellyfin "Allow Live TV Access" checkbox defaults to checked for every new
invitation, so new accounts get the Live TV library unless the admin unchecks it.
"""

import hashlib
import re

from app.models import ApiKey, Invitation

from tests.test_invite_transcode_audio_default import (
    _login,
    _make_admin,
    _make_jellyfin_server,
)


def test_invite_modal_renders_live_tv_checked_by_default(client, app, session):
    with app.app_context():
        _make_admin(session)
        server = _make_jellyfin_server(session)
        _login(client)

        resp = client.get(
            f"/invite?server_id={server.id}", headers={"HX-Request": "true"}
        )
        assert resp.status_code == 200
        body = resp.get_data(as_text=True)

        live_tv_input = re.search(
            rf'<input[^>]*id="allow_live_tv_{server.id}"[^>]*>', body
        )
        assert live_tv_input is not None
        assert "checked" in live_tv_input.group(0)


def test_api_invite_defaults_live_tv_true(client, app, session):
    with app.app_context():
        admin = _make_admin(session)
        server = _make_jellyfin_server(session)
        server.verified = True
        raw_key = "live-tv-default-key"
        session.add(
            ApiKey(
                name="live-tv-default",
                key_hash=hashlib.sha256(raw_key.encode()).hexdigest(),
                created_by_id=admin.id,
                is_active=True,
            )
        )
        session.commit()

        resp = client.post(
            "/api/invitations",
            json={"server_ids": [server.id]},
            headers={"X-API-Key": raw_key},
        )
        assert resp.status_code == 201, resp.get_data(as_text=True)

        invite = Invitation.query.order_by(Invitation.id.desc()).first()
        assert invite.allow_live_tv is True
