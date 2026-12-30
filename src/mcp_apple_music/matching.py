"""Finding the Apple song for a window entry (design D7): the source's ISRC →
Apple catalog, else a strict title-and-artist search. No other version is ever
substituted: no acceptable match means the track is unavailable."""

from __future__ import annotations

import re

from . import models as mo
from .apple_api import AppleMusicAPI
from .mirror import Match, _fold, event
from .rails import AppleError, RateLimited, UserTokenMissing, UserTokenRejected
from .store import Store

MISS_TTL_SECONDS = 86_400
NO_MATCH = "no ISRC match and no acceptable title match"
ARTIST_MISMATCH = "title match rejected for artist mismatch"
_SUFFIX = re.compile(r"\s+-\s+.*$")  # "- Remastered 2011", "- Radio Edit"
_BRACKETS = re.compile(r"\s*[(\[][^)\]]*[)\]]")  # "(feat. X)", "[Live]"


def norm_title(title: str) -> str:
    bare = _BRACKETS.sub("", _SUFFIX.sub("", title))
    return " ".join(re.findall(r"\w+", _fold(bare)))


def artists_overlap(artists: list[str], song: mo.Song) -> bool:
    return any(mo.matches(a, song.artist, *song.featured) for a in artists if a)


# For `match_songs`, which offers a guess and says so; the mirrors never guess.
_REMASTER = re.compile(
    r"\b(?:\d{4}\s+)?(?:digital(?:ly)?\s+)?remaster(?:ed)?(?:\s+version)?(?:\s+\d{4})?\b",
    re.IGNORECASE,
)
_ARTISTS = re.compile(
    r"\s*(?:[,;&+/]|\b(?:and|en|und|feat\.?|ft\.?|featuring)(?=\s))\s*", re.IGNORECASE
)


def split_artists(line: str) -> list[str]:
    """ "Florence and the Machine" -> Florence, Machine: lists and Apple join artists
    in different ways, so each is looked for on its own."""
    names = (re.sub(r"(?i)^the\s+", "", n.strip()) for n in _ARTISTS.split(line))
    return [n for n in names if n] or [line]


def _names(*lines: str) -> set[str]:
    return {_fold(n) for line in lines for n in split_artists(line)}


def _plain(title: str) -> str:
    return norm_title(title.replace("&", " and ")) or _fold(title)


def _version(title: str) -> set[str]:
    """What sets a version apart ("live", "remix", "pt 2"), without featured artists
    and remasters."""
    rest = _REMASTER.sub("", mo._FEATURED.sub("", title))
    extra = _BRACKETS.findall(rest) + _SUFFIX.findall(rest)
    return set(re.findall(r"\w+", _fold(" ".join(extra))))


def rank(title: str, artist: str, songs: list[mo.Song]) -> tuple[bool, list[mo.Song]]:
    """The songs that may be ``title`` by ``artist``, best first, and whether the first
    one surely is: same title, every artist credited, same version."""
    wanted, names = _plain(title), split_artists(artist)
    ranked = []
    for s in songs:
        found = _plain(s.title)
        if not (wanted in found or found in wanted) or not artists_overlap(names, s):
            continue
        doubts = (
            wanted != found,
            # whole names: "Queen" is not "Queen Latifah", nor a tribute band
            not _names(artist) <= _names(s.artist, *s.featured),
            _version(title) != _version(s.title),
        )
        ranked.append((doubts, s))
    ranked.sort(key=lambda r: r[0])  # stable: Apple's order among equals
    return bool(ranked) and not any(ranked[0][0]), [s for _, s in ranked]


class Matcher:
    def __init__(
        self,
        api: AppleMusicAPI,
        store: Store,
        miss_ttl: float = MISS_TTL_SECONDS,
    ) -> None:
        self.api = api
        self.store = store
        self.miss_ttl = miss_ttl

    async def __call__(self, entry) -> Match:
        key = entry["key"] or ""
        use_cache = key and entry["title"]
        cached = self.store.cached_match(key, self.miss_ttl) if use_cache else None
        if cached:
            return Match(
                cached["apple_song_id"],
                cached["method"],
                cached["duration_ms"],
                cached["isrc"],
                cached["reason"],
            )
        match = await self._find(entry)
        if key:
            self.store.put_match(
                key,
                apple_song_id=match.apple_song_id,
                method=match.method,
                isrc=match.isrc,
                duration_ms=match.duration_ms,
                reason=match.reason,
            )
        return match

    async def _find(self, entry) -> Match:
        title, album = entry["title"], entry["album"]
        # The feed joins artists with commas.
        artists = [a.strip() for a in (entry["artists"] or "").split(",")]
        isrc, duration = entry["isrc"], entry["duration_ms"]
        details = {"title": title, "artists": ", ".join(artists), "album": album}
        if not title:
            return Match(None, reason="no title")
        try:
            if isrc:
                read = await self.api.songs_by_isrc([isrc])
                if read.data:
                    s = mo.song(read.data[0])
                    ms = _duration(read.data[0]) or duration
                    return Match(s.id, "isrc", ms, isrc, **details)
                if read.possibly_throttled:  # an empty answer may be the throttle
                    raise RateLimited("api", 429, "empty ISRC answer while throttled")
            return await self._by_title(
                entry["mirror"], title, artists, isrc, duration, details
            )
        except (RateLimited, UserTokenMissing, UserTokenRejected):
            raise
        except AppleError as e:
            if e.status and 400 <= e.status < 500:  # this track's query, not Apple
                return Match(
                    None, isrc=isrc, reason=f"Apple refused the search: {e.reason}"
                )
            raise

    async def _by_title(self, mirror, title, artists, isrc, duration, details) -> Match:
        read = await self.api.search_catalog(
            f"{norm_title(title)} {artists[0] if artists else ''}".strip(), limit=10
        )
        if not read.data and read.possibly_throttled:
            raise RateLimited("api", 429, "empty search answer while throttled")
        wanted = norm_title(title)
        same_title = [r for r in read.data if norm_title(mo.song(r).title) == wanted]
        ok = [r for r in same_title if artists_overlap(artists, mo.song(r))]
        if not ok:
            reason = ARTIST_MISMATCH if same_title else NO_MATCH
            return Match(
                None, isrc=isrc, reason=reason, duration_ms=duration, **details
            )
        first = mo.song(ok[0])
        method = "title" if len(ok) == 1 else "title-ambiguous"
        if len(ok) > 1:
            event(
                "ambiguous_match",
                mirror,
                title=title,
                chosen=f"{first.title} – {first.artist} ({first.id})",
                alternatives=[
                    f"{s.title} – {s.artist} ({s.id})" for s in map(mo.song, ok[1:])
                ],
            )
        return Match(first.id, method, _duration(ok[0]) or duration, isrc, **details)


def _duration(resource: dict) -> int | None:
    return resource.get("attributes", {}).get("durationInMillis")
