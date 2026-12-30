"""Scripted Apple endpoints for httpx.MockTransport, and a settable clock."""

from __future__ import annotations

import base64
import json

import httpx

BUNDLE = "/assets/index~6da982354d.js"


class Apple:
    """Routes (method, path) to scripted responses; the last one repeats."""

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], list[httpx.Response]] = {}
        self.requests: list[httpx.Request] = []
        self.on("GET", "/v1/me/storefront", 200, {"data": [{"id": "nl"}]})

    def on(
        self, method: str, path: str, status: int, body=None, *, text=None, headers=None
    ) -> None:
        kw = {"json": body} if body is not None else {"text": text or ""}
        resp = httpx.Response(status, headers=headers, **kw)
        self.routes.setdefault((method, path), []).append(resp)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        queue = self.routes[(request.method, request.url.path)]
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        return answer(request) if callable(answer) else answer

    def sent(self, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path == path]


class Playlist:
    """A library playlist that both rails read page by page, append to and remove from."""

    def __init__(self, apple: Apple, path: str, tracks=(), total=True) -> None:
        self.path = path
        self.tracks = list(tracks)
        self.total = (
            total  # True: pages say the length; False: they don't; int: a wrong one
        )
        self.never_listed: set[str] = set()  # accepted, but never shows up
        self.listed_as: dict[str, str] = {}  # the library's copy goes in instead
        self.post_status = 204  # an error status still appends, as Apple's 5xx can
        for method, answer in (
            ("GET", self.page),
            ("POST", self.append),
            ("DELETE", self.remove),
        ):
            apple.routes[(method, path)] = [answer]

    def page(self, request: httpx.Request) -> httpx.Response:
        start = int(request.url.params.get("offset", 0))
        end = start + int(request.url.params.get("limit", 100))
        if not self.tracks[start:end]:
            return httpx.Response(404, json={"errors": []})
        body: dict = {"data": self.tracks[start:end]}
        if end < len(self.tracks):
            body["next"] = f"{self.path}?offset={end}"
        if self.total is not False:
            real = self.total is True
            body["meta"] = {"total": len(self.tracks) if real else self.total}
        return httpx.Response(200, json=body)

    def append(self, request: httpx.Request) -> httpx.Response:
        for d in json.loads(request.content)["data"]:
            if d["id"] not in self.never_listed:
                song = self.listed_as.get(d["id"], d["id"])
                self.tracks.append(playlist_track(song))
        return httpx.Response(self.post_status, json={"errors": [{"detail": "Oops"}]})

    def remove(self, request: httpx.Request) -> httpx.Response:
        gone = request.url.params["ids[library-songs]"]
        self.tracks.remove(next(t for t in self.tracks if t["id"] == gone))
        return httpx.Response(204)


def playlist_track(catalog: str) -> dict:
    return {
        "id": f"i.{catalog}",
        "type": "library-songs",
        "attributes": {
            "name": f"T{catalog}",
            "artistName": "Artist",
            "durationInMillis": 60_000,
            "playParams": {
                "id": f"i.{catalog}",
                "isLibrary": True,
                "catalogId": catalog,
            },
        },
    }


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def b64(obj) -> str:
    raw = json.dumps(obj, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def web_token(exp: int, n: int = 1) -> str:
    """Shaped like the real one (verified 2026-10-28): typ-first header, AMPWebPlay."""
    header = b64({"typ": "JWT", "alg": "ES256", "kid": "WebPlayKid"})
    claims = b64({"iss": "AMPWebPlay", "iat": exp - 70 * 86_400, "exp": exp, "n": n})
    return f"{header}.{claims}.c2lnbmF0dXJl"


def serve_web_player(apple: Apple, token: str) -> None:
    """music.apple.com as captured: browse 301s, the page names the bundle."""
    apple.on(
        "GET", "/us/browse", 301, headers={"Location": "https://music.apple.com/us/new"}
    )
    apple.on(
        "GET", "/us/new", 200, text=f'<script type="module" src="{BUNDLE}"></script>'
    )
    apple.on("GET", BUNDLE, 200, text=f'const Do="2644.9.0-external",qa="{token}";')
