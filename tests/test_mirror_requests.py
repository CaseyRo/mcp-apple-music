"""What one mirror sync sends to Apple, request by request, over the real rails.

The mirrors run unattended all day, so their traffic is pinned here: a change meant for
the tools must not alter it. A sync reads the whole playlist and confirms every write
against the whole playlist.
"""

from __future__ import annotations

import time

import httpx
import pytest

from mcp_apple_music.apple_api import AppleMusicAPI
from mcp_apple_music.apple_web import AppleWebPlayer
from mcp_apple_music.devtoken import DeveloperToken
from mcp_apple_music.library import Library
from mcp_apple_music.mirror import Engine, Track
from mcp_apple_music.store import Store

from .fakes import Apple, Playlist, playlist_track, serve_web_player, web_token
from .test_mirror import Matcher, rock

LIST = "/v1/me/library/playlists/p.rock"
TRACKS = f"{LIST}/tracks"
API, WEB = "api.music.apple.com", "amp-api.music.apple.com"
WHOLE = ["limit=100", "offset=100", "offset=200"]  # 230 tracks: three pages


@pytest.fixture
def apple() -> Apple:
    a = Apple()
    serve_web_player(a, web_token(int(time.time()) + 70 * 86_400))
    a.on("GET", LIST, 200, {"data": [{"id": "p.rock", "attributes": {"name": "x"}}]})
    return a


@pytest.fixture
async def engine(apple, keypair, tmp_path):
    transport = httpx.MockTransport(apple)
    api = AppleMusicAPI(
        DeveloperToken("T", "K", keypair[0]), lambda: "MUT", transport=transport
    )
    web = AppleWebPlayer(lambda: "MUT", transport=transport)

    async def no_sleep(_: float) -> None:
        pass

    store = Store(tmp_path / "state.db")
    yield Engine(store, Library(api, web, sleep=no_sleep), Matcher())
    store.close()
    await api.aclose()
    await web.aclose()


def traffic(apple: Apple) -> list[tuple[str, str, str]]:
    return [
        (r.method, r.url.host, str(r.url.query, "ascii")) for r in apple.sent(TRACKS)
    ]


async def adopt(engine, apple, total: bool):
    playlist = Playlist(
        apple, TRACKS, [playlist_track(str(n)) for n in range(230)], total
    )
    mirror = rock(playlist_id="p.rock", window_seconds=230 * 60)
    await engine.sync(mirror)
    apple.requests.clear()
    return playlist, mirror


@pytest.mark.parametrize("total", [True, False])
async def test_a_sync_reads_and_confirms_against_the_whole_playlist(
    engine, apple, total
):
    playlist, mirror = await adopt(engine, apple, total)
    engine.ingest(
        mirror, [Track("900", "Artist", "id900", duration_ms=60_000)], "webhook"
    )
    res = await engine.sync(mirror)
    assert (res.removed, res.added, res.repairs) == (["T0"], ["900 – Artist"], [])
    assert [t["id"] for t in playlist.tracks] == [
        *(f"i.{n}" for n in range(1, 230)),
        "i.900",
    ]
    api, web = (
        [("GET", API, q) for q in WHOLE],
        [("GET", WEB, q) for q in WHOLE],
    )
    assert traffic(apple) == [
        *api,  # the comparison with the window
        *web,
        ("DELETE", WEB, "ids%5Blibrary-songs%5D=i.0&mode=first"),
        *web,
        *api,
        ("POST", API, ""),
        *api,
    ]


async def test_a_sync_with_nothing_new_only_reads(engine, apple):
    _, mirror = await adopt(engine, apple, True)
    res = await engine.sync(mirror)
    assert (res.removed, res.added, res.repairs) == ([], [], [])
    assert traffic(apple) == [("GET", API, q) for q in WHOLE]


async def test_a_song_that_never_shows_up_is_read_back_four_times(engine, apple):
    playlist, mirror = await adopt(engine, apple, True)
    playlist.never_listed = {"900"}
    engine.ingest(mirror, [Track("900", "Artist", "id900", duration_ms=0)], "webhook")
    res = await engine.sync(mirror)
    assert res.added == [] and res.unavailable == ["900 – Artist"]
    sent = traffic(apple)
    after = sent[sent.index(("POST", API, "")) + 1 :]
    assert after == [("GET", API, q) for q in WHOLE] * 4


async def test_a_failed_add_fails_the_sync_and_marks_nothing(engine, apple):
    """Apple's 5xx on the write: nothing is recorded, and the next sync recounts."""
    playlist, mirror = await adopt(engine, apple, True)
    playlist.post_status = 500
    engine.ingest(mirror, [Track("900", "Artist", "id900", duration_ms=0)], "webhook")
    with pytest.raises(Exception, match="HTTP 500: Oops"):
        await engine.sync(mirror)
    assert traffic(apple)[-1] == ("POST", API, "")  # no read-back after an error
    playlist.post_status = 204
    apple.requests.clear()
    res = await engine.sync(mirror)  # it had landed: found, not added twice
    assert res.added == [] and res.repairs == []
    assert [m for m, _, _ in traffic(apple)] == ["GET"] * 3
