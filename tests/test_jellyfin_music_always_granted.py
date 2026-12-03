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
