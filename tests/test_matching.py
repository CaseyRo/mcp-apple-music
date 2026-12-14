"""Matching: the source's ISRC → Apple catalog, else a strict title-and-artist search."""

from __future__ import annotations

import json

import httpx
import pytest

from mcp_apple_music.apple_api import AppleMusicAPI
from mcp_apple_music.devtoken import DeveloperToken
from mcp_apple_music.matching import ARTIST_MISMATCH, NO_MATCH, Matcher, norm_title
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
