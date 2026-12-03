"""Every new Jellyfin account gets the Music library, whatever the invitation lists.

neexy sends the libraries enabled in sauron, and an admin's invitation may
name a subset; either way the Music library is added on top. Matched on
CollectionType "music", not on the name, which the admin localises ("Música").
Playlists need no permission of their own in Jellyfin: any account can create
them, as long as it can see the songs, which is what this grants.
"""

from tests.test_jellyfin_playlists_excluded import _apply, _folder_client

FOLDERS_WITH_MUSIC = [
    {"Id": "id-peliculas", "Name": "Peliculas", "CollectionType": "movies"},
    {"Id": "id-series", "Name": "Series", "CollectionType": "tvshows"},
    {"Id": "id-musica", "Name": "Música", "CollectionType": "music"},
    {"Id": "id-playlists", "Name": "Playlists", "CollectionType": "playlists"},
]


def test_music_is_added_when_the_invitation_leaves_it_out():
    client = _folder_client(FOLDERS_WITH_MUSIC)
    policy = _apply(client, ["id-peliculas", "id-series"])

    assert policy["EnableAllFolders"] is False
    assert policy["EnabledFolders"] == ["id-peliculas", "id-series", "id-musica"]


def test_music_is_not_duplicated_when_already_requested():
    client = _folder_client(FOLDERS_WITH_MUSIC)
    policy = _apply(client, ["id-peliculas", "id-musica"])

    assert policy["EnabledFolders"] == ["id-peliculas", "id-musica"]


def test_music_is_matched_by_collection_type_not_by_name():
    client = _folder_client(
        [
            {"Id": "id-pelis", "Name": "Peliculas", "CollectionType": "movies"},
            {"Id": "id-rolas", "Name": "Rolas", "CollectionType": "music"},
            {"Id": "id-decoy", "Name": "Music", "CollectionType": "movies"},
        ]
    )
    policy = _apply(client, ["id-pelis"])

    assert policy["EnabledFolders"] == ["id-pelis", "id-rolas"]


def test_every_music_library_is_added():
    client = _folder_client(
        [
            {"Id": "id-pelis", "Name": "Peliculas", "CollectionType": "movies"},
            {"Id": "id-musica", "Name": "Música", "CollectionType": "music"},
            {"Id": "id-conciertos", "Name": "Conciertos", "CollectionType": "Music"},
        ]
    )
    policy = _apply(client, ["id-pelis"])

    assert policy["EnabledFolders"] == ["id-pelis", "id-musica", "id-conciertos"]


def test_server_without_music_library_is_unchanged():
    client = _folder_client()
    policy = _apply(client, ["Peliculas"])

    assert policy["EnabledFolders"] == ["id-peliculas"]


def test_all_libraries_request_still_grants_everything():
    """An empty request already means every library, music included."""
    client = _folder_client(FOLDERS_WITH_MUSIC)
    policy = _apply(client, [])

    assert policy["EnableAllFolders"] is True
    assert policy["EnabledFolders"] == []


# ── Coming off the renewal screen ───────────────────────────────────────────
# A member restricted before 2026.12.1 has a snapshot without Music; renewing
# must not bring them back to an account that lacks it.

from tests.test_renewal_screen_client import (  # noqa: E402
    FOLDERS,
    _client,
    _FakeJellyfin,
    _restricted,
    _snapshot,
)

FOLDERS_WITH_MUSIC_AND_RENEWAL = [
    *FOLDERS,
    {"Id": "musica", "Name": "Música", "CollectionType": "music"},
]


def test_renewing_adds_music_to_a_snapshot_without_it():
    fake = _FakeJellyfin(_restricted(), folders=FOLDERS_WITH_MUSIC_AND_RENEWAL)

    assert _client(fake).unrestrict_user("jf-1", _snapshot()) is True

    assert fake.policy["EnableAllFolders"] is False
    assert fake.policy["EnabledFolders"] == ["pelis", "series", "cols", "musica"]


def test_renewing_keeps_music_once():
    fake = _FakeJellyfin(_restricted(), folders=FOLDERS_WITH_MUSIC_AND_RENEWAL)

    _client(fake).unrestrict_user("jf-1", _snapshot(EnabledFolders=["pelis", "musica"]))

    assert fake.policy["EnabledFolders"] == ["pelis", "musica"]


def test_renewing_an_all_libraries_snapshot_stays_all_libraries():
    fake = _FakeJellyfin(_restricted(), folders=FOLDERS_WITH_MUSIC_AND_RENEWAL)

    _client(fake).unrestrict_user(
        "jf-1", _snapshot(EnableAllFolders=True, EnabledFolders=[])
    )

    assert fake.policy["EnableAllFolders"] is True
    assert fake.policy["EnabledFolders"] == []


def test_renewing_without_a_snapshot_and_invitation_list_adds_music():
    fake = _FakeJellyfin(_restricted(), folders=FOLDERS_WITH_MUSIC_AND_RENEWAL)

    _client(fake).unrestrict_user("jf-1", None, fallback_folders=["pelis"])

    assert fake.policy["EnabledFolders"] == ["pelis", "musica"]


def test_renewing_on_a_server_without_music_is_unchanged():
    fake = _FakeJellyfin(_restricted())

    _client(fake).unrestrict_user("jf-1", _snapshot())

    assert fake.policy["EnabledFolders"] == ["pelis", "series", "cols"]
