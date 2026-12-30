"""Matching: the source's ISRC → Apple catalog, else a strict title-and-artist search."""

from __future__ import annotations

import json

import httpx
import pytest

from mcp_apple_music.apple_api import AppleMusicAPI
from mcp_apple_music.devtoken import DeveloperToken
from mcp_apple_music.matching import (
    ARTIST_MISMATCH,
    NO_MATCH,
    Matcher,
    norm_title,
    rank,
    split_artists,
)
from mcp_apple_music.models import song
from mcp_apple_music.store import Store

from .fakes import Apple, Clock

SID = "4uLU6hMCjMI75M1A2tKUQC"
SONGS = "/v1/catalog/nl/songs"
SEARCH = "/v1/catalog/nl/search"


def apple_song(id_: str, name: str, artist: str, ms: int = 200_000) -> dict:
    return {
        "id": id_,
        "type": "songs",
        "attributes": {"name": name, "artistName": artist, "durationInMillis": ms},
    }


@pytest.fixture
def apple() -> Apple:
    return Apple()


@pytest.fixture
async def matcher(apple, keypair, tmp_path):
    api = AppleMusicAPI(
        DeveloperToken("T", "K", keypair[0]),
        user_token=lambda: "MUT",
        transport=httpx.MockTransport(apple),
    )
    store = Store(tmp_path / "state.db", clock=Clock())
    yield Matcher(api, store)
    await api.aclose()
    store.close()


def entry(title="Dreams", artists="Fleetwood Mac", spotify_id=SID, **kw) -> dict:
    key = (
        f"spotify:{spotify_id}"
        if spotify_id
        else f"text:{title.lower()}|{artists.lower()}"
    )
    return {
        "mirror": "rock",
        "key": key,
        "spotify_id": spotify_id,
        "title": title,
        "artists": artists,
        "album": None,
        "duration_ms": None,
        "isrc": None,
        **kw,
    }


def test_version_suffixes_and_brackets_are_ignored():
    assert norm_title("Dreams - 2004 Remaster") == norm_title("Dreams") == "dreams"
    assert norm_title("Dopamine (feat. EYLR)") == "dopamine"
    assert norm_title("Café del Mar [Live]") == "cafe del mar"


async def test_isrc_match(matcher, apple):
    apple.on("GET", SONGS, 200, {"data": [apple_song("1", "Dreams", "Fleetwood Mac")]})
    m = await matcher(entry(isrc="USWB10403681"))
    assert (m.apple_song_id, m.method, m.isrc, m.duration_ms) == (
        "1",
        "isrc",
        "USWB10403681",
        200_000,
    )
    assert apple.sent(SONGS)[0].url.params["filter[isrc]"] == "USWB10403681"


async def test_unrelated_artist_is_rejected(matcher, apple):
    apple.on("GET", SONGS, 200, {"data": []})
    apple.on(
        "GET",
        SEARCH,
        200,
        {
            "results": {
                "songs": {"data": [apple_song("9", "Dreams", "The Cranberries")]}
            }
        },
    )
    m = await matcher(entry())
    assert (m.apple_song_id, m.reason) == (None, ARTIST_MISMATCH)


async def test_no_title_match(matcher, apple):
    apple.on("GET", SONGS, 200, {"data": []})
    apple.on("GET", SEARCH, 200, {"results": {}})
    assert (await matcher(entry())).reason == NO_MATCH


async def test_ambiguous_title_takes_the_first_and_logs_the_others(
    matcher, apple, capsys
):
    apple.on("GET", SONGS, 200, {"data": []})
    candidates = [apple_song(str(i), "Dreams", "Fleetwood Mac") for i in (1, 2, 3)]
    apple.on("GET", SEARCH, 200, {"results": {"songs": {"data": candidates}}})
    m = await matcher(entry())
    assert (m.apple_song_id, m.method) == ("1", "title-ambiguous")
    (line,) = [
        json.loads(x) for x in capsys.readouterr().err.splitlines() if "ambiguous" in x
    ]
    assert line["chosen"].endswith("(1)") and len(line["alternatives"]) == 2


async def test_cache_is_reused(matcher, apple):
    apple.on("GET", SONGS, 200, {"data": [apple_song("1", "Dreams", "Fleetwood Mac")]})
    await matcher(entry(isrc="USWB10403681"))
    calls = len(apple.requests)
    assert (await matcher(entry(isrc="USWB10403681"))).apple_song_id == "1"
    assert len(apple.requests) == calls


async def test_no_isrc_falls_back_to_title_search(matcher, apple):
    apple.on(
        "GET",
        SEARCH,
        200,
        {"results": {"songs": {"data": [apple_song("1", "Dreams", "Fleetwood Mac")]}}},
    )
    m = await matcher(entry())
    assert (m.apple_song_id, m.method, m.isrc) == ("1", "title", None)
    assert apple.sent(SEARCH)[0].url.params["term"] == "dreams Fleetwood Mac"
    assert apple.sent(SONGS) == []


async def test_apple_refusing_one_query_marks_it_unavailable(matcher, apple):
    apple.on("GET", SEARCH, 400, {"errors": [{"detail": "Invalid term"}]})
    m = await matcher(entry())
    assert m.apple_song_id is None and "Invalid term" in m.reason


# -- match_songs: a guess, and how sure it is --------------------------------------


@pytest.mark.parametrize(
    ("line", "names"),
    [
        ("Florence and the Machine", ["Florence", "Machine"]),
        ("Queen & David Bowie", ["Queen", "David Bowie"]),
        ("Mark Ronson ft. Bruno Mars", ["Mark Ronson", "Bruno Mars"]),
        ("Earth, Wind & Fire", ["Earth", "Wind", "Fire"]),
        ("Anderson", ["Anderson"]),
        ("The The", ["The"]),
        ("&", ["&"]),
    ],
)
def test_split_artists(line, names):
    assert split_artists(line) == names


@pytest.mark.parametrize(
    ("title", "artist", "found", "by", "sure"),
    [
        ("Dreams", "Fleetwood Mac", "Dreams (2004 Remaster)", "Fleetwood Mac", True),
        ("Dreams", "Fleetwood Mac", "Dreams - Remastered 2011", "Fleetwood Mac", True),
        ("Rock & Roll", "Led Zeppelin", "Rock and Roll", "Led Zeppelin", True),
        (
            "Under Pressure",
            "Queen and David Bowie",
            "Under Pressure",
            "Queen, David Bowie",
            True,
        ),
        (
            "Uptown Funk",
            "Mark Ronson ft. Bruno Mars",
            "Uptown Funk (feat. Bruno Mars)",
            "Mark Ronson",
            True,
        ),
        (
            "Live and Let Die",
            "Wings",
            "Live and Let Die",
            "Paul McCartney & Wings",
            True,
        ),
        # another version, part or credit: offered, never called sure
        ("Dreams", "Fleetwood Mac", "Dreams (Live)", "Fleetwood Mac", False),
        ("Blue Monday", "New Order", "Blue Monday - Hardfloor Mix", "New Order", False),
        (
            "Another Brick in the Wall (Part 2)",
            "Pink Floyd",
            "Another Brick in the Wall (Part 1)",
            "Pink Floyd",
            False,
        ),
        (
            "The Sound of Silence",
            "Simon & Garfunkel",
            "The Sound of Silence",
            "Paul Simon",
            False,
        ),
        (
            "Everybody's Talking",
            "Nilsson",
            "Everybody's Talkin'",
            "Harry Nilsson",
            False,
        ),
        ("Dreams", "Fleetwood Mac", "Dreams", "Fleetwood Mac Tribute Band", False),
        ("Crazy", "Seal", "Crazy", "Seal Team", False),
        # not a candidate at all
        ("Dreams", "Fleetwood Mac", "Dreams", "The Cranberries", None),
        ("Dreams", "Fleetwood Mac", "Sara", "Fleetwood Mac", None),
    ],
)
def test_rank_says_how_sure_it_is(title, artist, found, by, sure):
    is_sure, ranked = rank(title, artist, [song(apple_song("1", found, by))])
    assert (is_sure if ranked else None) is sure


def test_rank_puts_the_asked_version_first_and_keeps_apples_order():
    songs = [
        song(apple_song(str(i), name, "Eagles"))
        for i, name in enumerate(
            [
                "Hotel California (Live)",
                "Hotel California",
                "Hotel California (2013 Remaster)",
            ]
        )
    ]
    assert [s.id for s in rank("Hotel California", "Eagles", songs)[1]] == [
        "1",
        "2",
        "0",
    ]
    assert rank("Hotel California (Live)", "Eagles", songs)[1][0].id == "0"
