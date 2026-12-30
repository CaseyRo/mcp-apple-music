"""Playlist writes judged by their effect, not by Apple's HTTP status.

Each write is bracketed by two reads of the playlist and succeeds only if the
occurrence counts moved as asked: up after an add, down after a removal. Counts
rather than presence, because a playlist may already hold the song (repeats are
normal in a rolling window), and because they hold whether a removal takes out
one copy or all of them. Apple's reads can lag its writes, so a disagreeing
read-back is retried with growing delays before it counts as a failure.

``add_tracks`` (the mirrors, the canary) compares the whole playlist. ``add_at_end``
(the tools) reads only the end, so it takes as long on 2,000 tracks as on 20.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from .apple_api import AppleMusicAPI
from .apple_web import AppleWebPlayer
from .rails import (
    AppleError,
    RateLimited,
    Read,
    UserTokenMissing,
    UserTokenRejected,
)

NOT_ADDED = "not present after write"
NOT_REMOVED = "still present after removal"
# `add_at_end`: with a write that hung for its 30 s, still inside the portal's 60 s.
READ_BACK_SECONDS = 20


@dataclass
class Verified:
    rail: str
    ok: bool
    reason: str | None = None
    failed: list[str] = field(default_factory=list)  # ids whose write didn't take
    tracks: list[dict] | None = None  # the playlist as read back; None if unreadable
    stopped: str | None = None  # a removal loop broke off here; earlier ones went
    # Appends: the catalog ID the playlist lists each song under, in request order.
    # Apple may list the library's own copy, from another release, instead.
    listed: list[str | None] | None = None


@dataclass
class Appended:
    """What `add_at_end` found at the end of the playlist."""

    # (1-based position, track) of each song that is in
    landed: list[tuple[int, dict]] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)  # catalog IDs not found there
    count: int | None = None  # tracks in the playlist now
    write_error: AppleError | None = None  # Apple's answer, if it was an error
    read_error: AppleError | None = None  # the playlist could not be read back


def catalog_id(track: dict) -> str | None:
    pp = track.get("attributes", {}).get("playParams") or {}
    return pp.get("catalogId") or pp.get("id")


def track_id(track: dict) -> str | None:
    return track.get("id")


def _landed(start: int, tail: list[dict], song_ids: list[str]) -> Appended:
    """Which of ``song_ids`` are in ``tail``, the tracks from position ``start`` + 1."""
    left = Counter(song_ids)
    landed = []
    for position, track in enumerate(tail, start + 1):
        if left[catalog_id(track)] > 0:
            left[catalog_id(track)] -= 1
        elif len(tail) > len(song_ids):
            continue  # more came in than was sent: this one is someone else's
        # else it is ours, listed as the library's own copy from another release
        landed.append((position, track))
    missing = [] if len(landed) == len(song_ids) else list(left.elements())
    return Appended(landed, missing, start + len(tail))


class Library:
    def __init__(
        self,
        api: AppleMusicAPI,
        web: AppleWebPlayer,
        delays: tuple[float, ...] = (1.0, 2.0, 4.0),
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.api = api
        self.web = web
        self._delays = delays
        self._sleep = sleep

    async def add_tracks(self, playlist_id: str, song_ids: list[str]) -> Verified:
        """Append catalog songs; verified against the documented rail's listing.

        Apple appends at the end in order, so the add is confirmed when the playlist
        grew by exactly these songs with everything before them unchanged. That
        holds even when Apple lists a song under another catalog ID (it uses the
        library's copy if there is one, which may come from another release)."""
        read = functools.partial(self.api.playlist_tracks, playlist_id)
        prior = (await read()).data
        await self.api.append_tracks(playlist_id, song_ids)
        return await self._settle(
            self.api.rail,
            read,
            catalog_id,
            Counter(map(catalog_id, prior)),
            Counter(song_ids),
            +1,
            NOT_ADDED,
            appended=([track_id(t) for t in prior], len(song_ids)),
        )

    async def add_at_end(self, playlist_id: str, song_ids: list[str]) -> Appended:
        """`add_tracks` without reading the whole playlist: confirmed when exactly
        these songs follow the track that was last before the add.

        Apple can fail a write that landed, and a read-back can fail once: both are
        settled by what the playlist shows. Raises when Apple refused the write."""
        count, last = await self._end(playlist_id)
        write_error: AppleError | None = None
        try:
            await self.api.append_tracks(playlist_id, song_ids)
        except (RateLimited, UserTokenMissing, UserTokenRejected):
            raise
        except AppleError as e:
            if e.status and e.status < 500:
                raise
            write_error = e
        result = Appended(missing=song_ids)
        with contextlib.suppress(TimeoutError):  # then what was read by now counts
            async with asyncio.timeout(READ_BACK_SECONDS):
                for delay in (0.0, *self._delays):
                    if delay:
                        await self._sleep(delay)
                    try:
                        end = await self._after(playlist_id, count, last, song_ids)
                    except AppleError as e:
                        result.read_error = e
                        if isinstance(e, RateLimited):  # more reads prolong it
                            break
                        continue
                    result = _landed(*end, song_ids)
                    if not result.missing:
                        break
        result.write_error = write_error
        return result

    async def _end(self, playlist_id: str) -> tuple[int, str | None]:
        """How many tracks the playlist holds, and the ID of the last one."""
        read = await self.api.playlist_tracks(playlist_id, limit=1)
        count = read.total
        if count == 0:
            return 0, None
        if count and count > 1:
            read = await self.api.playlist_tracks(playlist_id, offset=count - 1)
        # Apple's total is checked, not trusted: one track, and no more, sits there.
        if not count or len(read.data) != 1:
            read = await self.api.playlist_tracks(playlist_id)
            count = len(read.data)
        return count, track_id(read.data[-1]) if read.data else None

    async def _after(
        self, playlist_id: str, count: int, last: str | None, song_ids: list[str]
    ) -> tuple[int, list[dict]]:
        """The tracks after the first ``count``, and how many come before them."""
        read = await self.api.playlist_tracks(playlist_id, offset=max(count - 1, 0))
        if not count:
            return 0, read.data
        if read.data and track_id(read.data[0]) == last:
            return count, read.data[1:]
        # Tracks above the end moved meanwhile: judge by the end of the whole list.
        tracks = (await self.api.playlist_tracks(playlist_id)).data
        start = max(len(tracks) - len(song_ids), 0)
        if [catalog_id(t) for t in tracks[start:]] == song_ids:
            return start, tracks[start:]
        raise AppleError(
            self.api.rail, None, "the playlist changed while the songs were added"
        )

    async def remove_tracks(self, playlist_id: str, track_ids: list[str]) -> Verified:
        """Remove one copy, the topmost, per listed ID (as the web-player listing
        gives them); list an ID twice to remove two copies."""
        read = functools.partial(self.web.playlist_tracks, playlist_id)
        before = Counter(map(track_id, (await read()).data))
        error: AppleError | None = None
        removed_any = False
        for tid in track_ids:
            try:
                await self.web.remove_track(playlist_id, tid)
            except AppleError as e:
                if not removed_any:
                    raise  # nothing was written; the caller gets Apple's answer as is
                error = e  # some removals went through: report what the playlist shows
                break
            removed_any = True
        result = await self._settle(
            self.web.rail, read, track_id, before, Counter(track_ids), -1, NOT_REMOVED
        )
        if error:
            result.stopped = str(error)
        return result

    async def _settle(
        self,
        rail: str,
        read: Callable[[], Awaitable[Read]],
        key: Callable[[dict], str | None],
        before: Counter,
        need: Counter,
        direction: int,
        reason: str,
        appended: tuple[list[str | None], int] | None = None,
    ) -> Verified:
        failed: list[str] = list(need)
        tracks: list[dict] | None = None
        for delay in (0.0, *self._delays):
            if delay:
                await self._sleep(delay)
            try:
                tracks = (await read()).data
            except AppleError as e:
                return Verified(
                    rail,
                    False,
                    f"accepted by Apple, but the read-back failed: {e}",
                    list(need),
                )
            if appended:
                prefix, n = appended
                head = [track_id(t) for t in tracks[: len(prefix)]]
                if len(tracks) == len(prefix) + n and head == prefix:
                    # A track gone from the catalog lists no catalog ID: its library ID
                    # is then the only stable name for it.
                    tail = [catalog_id(t) or track_id(t) for t in tracks[len(prefix) :]]
                    return Verified(rail, True, tracks=tracks, listed=tail)
            after = Counter(map(key, tracks))
            failed = [
                i for i, n in need.items() if (after[i] - before[i]) * direction < n
            ]
            if not failed:
                return Verified(rail, True, tracks=tracks)
        return Verified(rail, False, reason, failed, tracks)
