"""Writes are verified by read-back: a 2xx is not a success until the playlist agrees."""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from mcp_apple_music.apple_api import AppleMusicAPI
from mcp_apple_music.apple_web import AppleWebPlayer
from mcp_apple_music.devtoken import DeveloperToken
from mcp_apple_music.library import NOT_ADDED, NOT_REMOVED, Library
from mcp_apple_music.rails import AppleError

from .fakes import Apple, Playlist, playlist_track, serve_web_player, web_token

TRACKS = "/v1/me/library/playlists/p.1/tracks"


def lib_track(library_id: str, catalog: str) -> dict:
    """A playlist track as the documented rail lists it."""
    return {
        "id": library_id,
        "type": "library-songs",
        "attributes": {
            "playParams": {"id": library_id, "isLibrary": True, "catalogId": catalog}
        },
    }


def listing(*tracks: dict) -> dict:
    return {"data": list(tracks)}


def web_listing(*ids: str) -> dict:
    return {"data": [{"id": i, "type": "library-songs"} for i in ids]}


@pytest.fixture
def apple() -> Apple:
    a = Apple()
    serve_web_player(a, web_token(int(time.time()) + 70 * 86_400))
    return a


@pytest.fixture
async def library(apple, keypair):
    transport = httpx.MockTransport(apple)
    api = AppleMusicAPI(
        DeveloperToken("T", "K", keypair[0]), lambda: "MUT", transport=transport
    )
    web = AppleWebPlayer(lambda: "MUT", transport=transport)
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    lib = Library(api, web, sleep=sleep)
    lib.slept = slept
    yield lib
    await api.aclose()
    await web.aclose()


# -- adds ---------------------------------------------------------------------


async def test_add_confirmed(library, apple):
    apple.on("GET", TRACKS, 404, {"errors": []})  # empty playlist before
    apple.on(
        "GET", TRACKS, 200, listing(lib_track("i.1", "s1"), lib_track("i.2", "s2"))
    )
    apple.on("POST", TRACKS, 204)
    result = await library.add_tracks("p.1", ["s1", "s2"])
    assert (result.rail, result.ok, result.reason, result.failed) == (
        "api",
        True,
        None,
        [],
    )
    assert len(result.tracks) == 2 and library.slept == []


async def test_add_listed_under_the_librarys_own_copy(library, apple):
    """Live 2026-10-29: catalog 185868578 went in as the library's 323489066, the
    same recording from another album. The playlist grew by one: that's the add."""
    apple.on("GET", TRACKS, 200, listing(lib_track("i.1", "s1")))
    apple.on(
        "GET",
        TRACKS,
        200,
        listing(lib_track("i.1", "s1"), lib_track("i.EY", "323489066")),
    )
    apple.on("POST", TRACKS, 204)
    result = await library.add_tracks("p.1", ["185868578"])
    assert (result.ok, result.listed) == (True, ["323489066"])


async def test_add_2xx_but_absent_is_a_failure(library, apple):
    apple.on("GET", TRACKS, 200, listing(lib_track("i.1", "s1")))
    apple.on("POST", TRACKS, 204)
    result = await library.add_tracks("p.1", ["s2"])
    assert (result.ok, result.reason, result.failed) == (False, NOT_ADDED, ["s2"])
    assert library.slept == [1.0, 2.0, 4.0]  # retried for lag before giving up
    assert [t["id"] for t in result.tracks] == ["i.1"]


async def test_add_survives_read_lag(library, apple):
    apple.on("GET", TRACKS, 404, {"errors": []})
    apple.on("GET", TRACKS, 404, {"errors": []})  # first read-back: not there yet
    apple.on("GET", TRACKS, 200, listing(lib_track("i.1", "s1")))
    apple.on("POST", TRACKS, 204)
    result = await library.add_tracks("p.1", ["s1"])
    assert result.ok and library.slept == [1.0]


async def test_add_of_a_repeat_needs_a_second_copy(library, apple):
    """A heavy-rotation song is already in the window: one copy is not proof."""
    apple.on("GET", TRACKS, 200, listing(lib_track("i.1", "s1")))
    apple.on("POST", TRACKS, 204)
    assert not (await library.add_tracks("p.1", ["s1"])).ok

    apple.routes[("GET", TRACKS)] = [
        httpx.Response(200, json=listing(lib_track("i.1", "s1"))),
        httpx.Response(
            200, json=listing(lib_track("i.1", "s1"), lib_track("i.1", "s1"))
        ),
    ]
    assert (await library.add_tracks("p.1", ["s1"])).ok


async def test_accepted_add_with_failed_read_back_is_unverified(library, apple):
    apple.on("GET", TRACKS, 404, {"errors": []})
    apple.on("GET", TRACKS, 429, {})
    apple.on("POST", TRACKS, 204)
    result = await library.add_tracks("p.1", ["s1"])
    assert not result.ok and result.tracks is None
    assert result.reason.startswith("accepted by Apple, but the read-back failed")


async def test_rejected_add_raises_before_any_claim(library, apple):
    apple.on("GET", TRACKS, 404, {"errors": []})
    apple.on("POST", TRACKS, 400, {"errors": [{"detail": "Invalid song id"}]})
    with pytest.raises(AppleError, match="Invalid song id"):
        await library.add_tracks("p.1", ["bogus"])


# -- adds that read only the end ------------------------------------------------


def long_playlist(apple, n: int = 230, **kw) -> Playlist:
    return Playlist(apple, TRACKS, [playlist_track(str(i)) for i in range(n)], **kw)


def reads(apple) -> list[str]:
    return [str(r.url.query, "ascii") for r in apple.sent(TRACKS) if r.method == "GET"]


def ids(result) -> list[tuple[int, str]]:
    return [(position, t["id"]) for position, t in result.landed]


async def test_add_at_end_reads_only_the_end(library, apple):
    long_playlist(apple)
    result = await library.add_at_end("p.1", ["a", "b"])
    assert (ids(result), result.missing, result.count) == (
        [(231, "i.a"), (232, "i.b")],
        [],
        232,
    )
    end = "limit=100&offset=229"
    assert reads(apple) == ["limit=1", end, end] and library.slept == []


@pytest.mark.parametrize("total", [False, 200, 300])
async def test_add_at_end_counts_when_apples_total_is_missing_or_wrong(
    library, apple, total
):
    long_playlist(apple, total=total)
    result = await library.add_at_end("p.1", ["a"])
    assert (ids(result), result.missing, result.count) == ([(231, "i.a")], [], 231)


@pytest.mark.parametrize("before", [0, 1, 100])
async def test_add_at_end_of_a_short_playlist(library, apple, before):
    long_playlist(apple, before)
    result = await library.add_at_end("p.1", ["a"])
    assert (ids(result), result.count) == ([(before + 1, "i.a")], before + 1)


async def test_add_at_end_of_the_last_song_again_needs_a_second_copy(library, apple):
    playlist = long_playlist(apple, 3)
    result = await library.add_at_end("p.1", ["2", "2"])
    assert ids(result) == [(4, "i.2"), (5, "i.2")] and result.missing == []
    playlist.never_listed = {"2"}
    result = await library.add_at_end("p.1", ["2"])
    assert (result.landed, result.missing) == ([], ["2"])
    assert library.slept == [1.0, 2.0, 4.0]  # retried for lag before giving up


async def test_add_at_end_follows_the_librarys_own_copy(library, apple):
    long_playlist(apple).listed_as = {"185868578": "323489066"}
    result = await library.add_at_end("p.1", ["185868578", "b"])
    assert ids(result) == [(231, "i.323489066"), (232, "i.b")]
    assert result.missing == []


async def test_add_at_end_while_tracks_above_it_leave(library, apple):
    """A mirror sync or a removal in between moves the end: found all the same."""
    playlist = long_playlist(apple)
    append = playlist.append

    def meanwhile(request):
        del playlist.tracks[:2]
        return append(request)

    apple.routes[("POST", TRACKS)] = [meanwhile]
    result = await library.add_at_end("p.1", ["a", "b"])
    assert (ids(result), result.missing) == ([(229, "i.a"), (230, "i.b")], [])

    playlist.never_listed = {"c"}  # moved, and the song isn't there: no claim
    result = await library.add_at_end("p.1", ["c"])
    assert result.landed == [] and "playlist changed" in str(result.read_error)


async def test_add_at_end_leaves_out_what_someone_else_added(library, apple):
    playlist = long_playlist(apple)
    append = playlist.append

    def meanwhile(request):
        playlist.tracks.append(playlist_track("theirs"))
        return append(request)

    apple.routes[("POST", TRACKS)] = [meanwhile]
    result = await library.add_at_end("p.1", ["a"])
    assert (ids(result), result.count) == ([(232, "i.a")], 232)


async def test_add_at_end_survives_read_lag(library, apple):
    apple.on("GET", TRACKS, 404, {"errors": []})
    apple.on("GET", TRACKS, 404, {"errors": []})  # first read-back: not there yet
    apple.on("GET", TRACKS, 200, listing(lib_track("i.1", "s1")))
    apple.on("POST", TRACKS, 204)
    result = await library.add_at_end("p.1", ["s1"])
    assert ids(result) == [(1, "i.1")] and library.slept == [1.0]


async def test_add_at_end_with_a_failed_read_back_claims_nothing(library, apple):
    apple.on("GET", TRACKS, 404, {"errors": []})
    apple.on("GET", TRACKS, 429, {})
    apple.on("POST", TRACKS, 204)
    result = await library.add_at_end("p.1", ["s1"])
    assert result.landed == [] and result.read_error.status == 429
    assert result.count is None and library.slept == []  # more reads prolong a 429


@pytest.mark.parametrize("status", [500, 504])
async def test_add_at_end_that_apple_failed_but_landed(library, apple, status):
    long_playlist(apple).post_status = status
    result = await library.add_at_end("p.1", ["a", "b"])
    assert ids(result) == [(231, "i.a"), (232, "i.b")] and result.missing == []
    assert result.write_error.status == status


async def test_add_at_end_reports_the_part_that_landed(library, apple):
    long_playlist(apple).never_listed = {"b"}
    result = await library.add_at_end("p.1", ["a", "b", "c"])
    assert ids(result) == [(231, "i.a"), (232, "i.c")]
    assert (result.missing, result.count) == (["b"], 232)
    assert library.slept == [1.0, 2.0, 4.0]


@pytest.mark.parametrize("status", [403, 500, 504])
async def test_add_at_end_reads_back_again_after_a_hiccup(library, apple, status):
    playlist = long_playlist(apple, 0)
    apple.routes[("GET", TRACKS)] = [
        playlist.page,
        httpx.Response(status, json={"errors": [{"detail": "hiccup"}]}),
        playlist.page,
    ]
    result = await library.add_at_end("p.1", ["a"])
    assert ids(result) == [(1, "i.a")] and library.slept == [1.0]


@pytest.mark.parametrize("status", [400, 401, 403, 404, 429])
async def test_add_at_end_that_apple_refused_raises(library, apple, status):
    long_playlist(apple)
    apple.routes[("POST", TRACKS)] = [httpx.Response(status, json={})]
    with pytest.raises(AppleError) as e:
        await library.add_at_end("p.1", ["a"])
    assert e.value.status == status and len(reads(apple)) == 2  # both before the add


async def test_add_at_end_stops_reading_back_in_time(library, apple, monkeypatch):
    monkeypatch.setattr("mcp_apple_music.library.READ_BACK_SECONDS", 0.05)
    library._sleep = asyncio.sleep
    long_playlist(apple).never_listed = {"b"}
    result = await library.add_at_end("p.1", ["a", "b"])  # the first retry waits 1 s
    assert (ids(result), result.missing) == ([(231, "i.a")], ["b"])


# -- removals -----------------------------------------------------------------


async def test_remove_confirmed(library, apple):
    apple.on("GET", TRACKS, 200, web_listing("i.A", "i.B"))
    apple.on("GET", TRACKS, 200, web_listing("i.B"))
    apple.on("DELETE", TRACKS, 204)
    result = await library.remove_tracks("p.1", ["i.A"])
    assert (result.rail, result.ok) == ("web", True)
    assert apple.sent(TRACKS)[1].method == "DELETE"
    assert apple.sent(TRACKS)[1].url.host == "amp-api.music.apple.com"


async def test_remove_2xx_but_present_is_a_failure(library, apple):
    apple.on("GET", TRACKS, 200, web_listing("i.A", "i.B"))
    apple.on("DELETE", TRACKS, 204)
    result = await library.remove_tracks("p.1", ["i.A"])
    assert (result.ok, result.reason, result.failed) == (False, NOT_REMOVED, ["i.A"])


async def test_removing_two_copies_sends_two_removals(library, apple):
    """Copies share one ID; each listed ID removes one copy, the topmost."""
    apple.on("GET", TRACKS, 200, web_listing("i.A", "i.B", "i.A"))
    apple.on("GET", TRACKS, 200, web_listing("i.B"))
    apple.on("DELETE", TRACKS, 204)
    result = await library.remove_tracks("p.1", ["i.A", "i.A"])
    deletes = [r for r in apple.sent(TRACKS) if r.method == "DELETE"]
    assert result.ok and len(deletes) == 2
    assert {r.url.params["mode"] for r in deletes} == {"first"}


async def test_over_removal_is_visible_in_the_read_back(library, apple):
    """If Apple ever removed more than asked, the caller sees the playlist as it is."""
    apple.on("GET", TRACKS, 200, web_listing("i.A", "i.A", "i.B"))
    apple.on("GET", TRACKS, 200, web_listing("i.B"))
    apple.on("DELETE", TRACKS, 204)
    result = await library.remove_tracks("p.1", ["i.A"])
    assert result.ok and [t["id"] for t in result.tracks] == ["i.B"]


async def test_first_removal_rejected_raises(library, apple):
    apple.on("GET", TRACKS, 200, web_listing("i.A"))
    apple.on("DELETE", TRACKS, 404, {"errors": [{"detail": "Not found"}]})
    with pytest.raises(AppleError, match="Not found"):
        await library.remove_tracks("p.1", ["i.A"])


async def test_partial_removal_reports_what_happened(library, apple):
    apple.on("GET", TRACKS, 200, web_listing("i.A", "i.B"))
    apple.on("GET", TRACKS, 200, web_listing("i.B"))
    apple.on("DELETE", TRACKS, 204)
    apple.on("DELETE", TRACKS, 500, {"errors": [{"detail": "Upstream error"}]})
    result = await library.remove_tracks("p.1", ["i.A", "i.B"])
    assert not result.ok and result.failed == ["i.B"] and result.reason == NOT_REMOVED
    assert result.stopped == "web rail: HTTP 500: Upstream error"
