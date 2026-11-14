"""After "¡Conectado!" the page must make the NEXT device obvious.

Measured with a real member on 2026-11-13: after the first success the old
code stayed in the box and nothing said another device could follow, so the
question was "do I clear it and type the new one?". The answer is yes, and the
page now says so: the box empties itself, the message invites the next code,
and a counter shows how many went through in this session.
"""

import pytest

from app.extensions import db
from app.models import MediaServer, User
from app.services.wizard_identity import WIZARD_USER_IDS_KEY

QC_CONNECTED_HEADER = "X-QC-Connected"


class _Response:
    def __init__(self, status_code=200, text="true"):
        self.status_code = status_code
        self.text = text


@pytest.fixture
def setup(session, monkeypatch):
    server = MediaServer(
        name="Neexy",
        server_type="jellyfin",
        url="http://jelly.local",
        external_url="https://tv.example.net",
        api_key="admin-api-key",
    )
    db.session.add(server)
    db.session.commit()
    user = User(token="jf-1", username="buyer01", code="INVITE1", server_id=server.id)
    db.session.add(user)
    db.session.commit()

    replies = []

    def fake_post(url, params=None, headers=None, timeout=None):
        return replies.pop(0) if replies else _Response()

    monkeypatch.setattr("app.services.media.jellyfin.requests.post", fake_post)
    return server, user, replies


def _login(client, server, user):
    with client.session_transaction() as sess:
        sess["wizard_access"] = "INVITE1"
        sess[WIZARD_USER_IDS_KEY] = {str(server.id): user.id}


def test_success_is_flagged_so_the_page_can_clear_the_box(client, setup):
    server, user, _ = setup
    _login(client, server, user)

    response = client.post("/wizard/quick-connect", data={"code": "111111"})

    assert response.status_code == 200
    assert response.headers.get(QC_CONNECTED_HEADER) == "1"


def test_a_failure_is_not_flagged(client, setup):
    server, user, replies = setup
    _login(client, server, user)
    replies.append(_Response(404, "Error processing request."))

    response = client.post("/wizard/quick-connect", data={"code": "000000"})

    assert QC_CONNECTED_HEADER not in response.headers


def test_success_invites_the_next_device_and_counts(client, setup):
    server, user, replies = setup
    _login(client, server, user)

    first = client.post("/wizard/quick-connect", data={"code": "111111"})
    html = first.get_data(as_text=True)
    assert "¡Conectado!" in html
    assert "¿Tienes otro dispositivo?" in html
    assert "Dispositivos conectados en esta sesión: 1" in html

    # A failed code in between does not count.
    replies.append(_Response(404, "Error processing request."))
    client.post("/wizard/quick-connect", data={"code": "000000"})

    second = client.post("/wizard/quick-connect", data={"code": "222222"})
    assert "Dispositivos conectados en esta sesión: 2" in second.get_data(as_text=True)


def test_the_count_is_per_account(client, setup):
    """A browser that later syncs a DIFFERENT account starts again at 1."""
    server, user, _ = setup
    _login(client, server, user)
    client.post("/wizard/quick-connect", data={"code": "111111"})

    other = User(token="jf-2", username="buyer02", code="INVITE2", server_id=server.id)
    db.session.add(other)
    db.session.commit()
    with client.session_transaction() as sess:
        sess[WIZARD_USER_IDS_KEY] = {str(server.id): other.id}

    response = client.post("/wizard/quick-connect", data={"code": "333333"})
    assert "Dispositivos conectados en esta sesión: 1" in response.get_data(
        as_text=True
    )


def test_the_form_clears_its_code_after_a_success(app, setup, monkeypatch):
    """The reset is wired to the success header, not to any 200: an invalid
    code also answers 200 and must stay in the box to be corrected."""
    server, _, _ = setup
    monkeypatch.setattr(
        "app.services.media.jellyfin.JellyfinClient.quick_connect_enabled",
        lambda self: True,
    )
    from app.services.wizard_widgets import WIDGET_REGISTRY

    with app.test_request_context():
        html = WIDGET_REGISTRY["quick_connect"].render(
            "jellyfin", {"server_id": server.id, "server_name": "Neexy"}
        )

    assert "hx-on::after-request" in html
    assert QC_CONNECTED_HEADER in html
    assert "this.reset()" in html
