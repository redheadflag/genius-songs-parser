#!/usr/bin/env python3
"""
genius_discography.py
=====================

Fetch an artist's discography from the Genius API.

Given a Genius artist URL (e.g. https://genius.com/artists/Kendrick-lamar) -- or
a bare numeric artist id -- the script resolves that exact artist and prints:

  * all single tracks       -> songs by the artist that are not on any album
  * all albums              -> and, for each album, its full track list
  * featuring tracks        -> songs where the artist is only a guest / feature

Unreleased material (snippets, leaks, etc.) is flagged: Genius marks such songs
with lyrics_state == "unreleased" (the "*" you see on the site). Those tracks are
labelled "[unreleased]" in the output, and an album whose tracks are all
unreleased is tagged as a snippet/unreleased collection. Set SKIP_UNRELEASED to
drop them entirely instead.

--------------------------------------------------------------------------------
Authentication
--------------------------------------------------------------------------------
Genius mints an access token from your app's CLIENT_ID / CLIENT_SECRET via the
OAuth 2.0 ``client_credentials`` grant (HTTP Basic auth against /oauth/token).
That token is equivalent to the "Client Access Token" shown on the Genius API
client management page and is enough for every read-only endpoint used here.

Credentials are read from a .env file in the working directory (or next to this
script). Copy .env.example to .env and fill it in:

    GENIUS_CLIENT_ID=...
    GENIUS_CLIENT_SECRET=...
    GENIUS_ACCESS_TOKEN=          # optional; skips the token exchange if set

Register an app at https://genius.com/api-clients to get the credentials.

--------------------------------------------------------------------------------
Endpoints used
--------------------------------------------------------------------------------
Documented public API (https://api.genius.com):
    GET /artists/:id           (resolve / confirm the artist)
    GET /artists/:id/songs

The numeric artist id is read out of the artist page's HTML (the slug URL you
paste doesn't contain it). A bare id, or an api.genius.com/artists/<id> URL, is
used directly with no page fetch.

Undocumented internal web API (https://genius.com/api) -- used ONLY because the
public API exposes no way to list an artist's albums. These are best-effort and
can change without notice; the script degrades gracefully if they fail (albums
simply come back empty and every own-track is then reported as a single):
    GET /artists/:id/albums
    GET /albums/:id/tracks

Requires: requests  (pip install requests)
Usage:    python genius_discography.py https://genius.com/artists/Kendrick-lamar
          python genius_discography.py 1421      # a bare artist id also works
          python genius_discography.py           # prompts for the URL / id
"""

from __future__ import annotations

import argparse
import base64
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import requests

# --------------------------------------------------------------------------- #
# Secrets -- loaded from a .env file (see .env.example).                       #
# --------------------------------------------------------------------------- #
def load_dotenv(path: str = ".env") -> None:
    """Minimal .env loader (no external dependency).

    Reads KEY=VALUE lines from `path` (searched in the current directory, then
    next to this script) into os.environ. Supports comments (#), blank lines,
    optional `export ` prefixes, and single/double quoted values. Real
    environment variables already set take precedence and are never overwritten.
    """
    candidates = [Path(path), Path(__file__).resolve().parent / path]
    env_file = next((p for p in candidates if p.is_file()), None)
    if env_file is None:
        return
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)  # don't clobber real env vars


load_dotenv()

# Required (from .env):
CLIENT_ID = os.getenv("GENIUS_CLIENT_ID", "")
CLIENT_SECRET = os.getenv("GENIUS_CLIENT_SECRET", "")
# Optional: a ready-made Client Access Token skips the credentials exchange.
ACCESS_TOKEN = os.getenv("GENIUS_ACCESS_TOKEN", "")

# --------------------------------------------------------------------------- #
# Other constants (tweak freely).                                             #
# --------------------------------------------------------------------------- #
API_BASE = "https://api.genius.com"        # documented public API
WEB_API_BASE = "https://genius.com/api"    # undocumented internal API (albums)
TOKEN_URL = f"{API_BASE}/oauth/token"

PER_PAGE = 50            # Genius caps page size at 50
MAX_PAGES = 200          # safety guard against runaway pagination
REQUEST_TIMEOUT = 20     # seconds per HTTP request
MAX_RETRIES = 4          # retries on 429 / 5xx / network hiccups
RETRY_BACKOFF = 2.0      # seconds, multiplied by the attempt number
THROTTLE = 0.2           # polite pause between successful calls (seconds)
USER_AGENT = "genius-discography/1.0 (+https://example.com)"
# The artist *page* is HTML, not JSON; a browser-like UA avoids being blocked.
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

SONG_SORT = "title"      # "title" | "popularity" | "release_date"

# Genius tags songs it considers not-yet-released with lyrics_state "unreleased"
# (rendered with a "*" on the website). Set True to omit them from the output
# entirely; leave False to keep them but label them "[unreleased]".
SKIP_UNRELEASED = False
UNRELEASED_STATE = "unreleased"

# Genius embeds an English translation in the title of non-Latin songs, e.g.
# "УБИТЫЙ (KILLED)"; there is no separate field for it. When True, that trailing
# gloss is stripped. A Cyrillic parenthetical is kept as a real part of the
# title, so "Мысли (Читаю о драгах) (Thoughts)" -> "Мысли (Читаю о драгах)".
STRIP_TITLE_TRANSLATIONS = True
# Trailing Latin parentheticals that are credits, not translations -> keep them.
KEEP_PAREN_PREFIXES = ("feat", "ft", "prod", "remix", "rmx", "with", "live", "cover", "bonus")

# /artists/:id/songs also lists songs the artist only produced, wrote, or mixed.
# FEATURE_MODE decides what lands in the "features & contributions" section:
#   "featured_only" - only songs where the artist is in featured_artists (fast;
#                     no extra requests, but misses uncredited-as-feature work).
#   "creative"      - featured performers PLUS creative credits (writer, lyricist,
#                     producer, vocals, ...), while dropping technical-only credits
#                     (mixing/mastering/recording engineer). Needs one /songs/:id
#                     request per non-featured candidate to read its role fields.
#   "all"           - every non-primary credit, technical roles included.
FEATURE_MODE = "creative"
# Custom-performance labels treated as technical (non-artistic). A song where the
# artist appears ONLY in roles matching these is dropped under "creative" mode.
TECHNICAL_ROLE_KEYWORDS = (
    "engineer", "mixing", "mastering", "recording", "mixed", "mastered",
    "recorded", "editor", "technician", "programming",
)


# --------------------------------------------------------------------------- #
# Data models                                                                 #
# --------------------------------------------------------------------------- #
@dataclass
class Track:
    song_id: int
    title: str
    url: str
    primary_artist: str
    featured_artists: list[str] = field(default_factory=list)
    lyrics_state: str = "complete"  # e.g. complete | unreleased | instrumental
    roles: list[str] = field(default_factory=list)  # this artist's credited roles

    @property
    def unreleased(self) -> bool:
        return self.lyrics_state == UNRELEASED_STATE


@dataclass
class Album:
    album_id: int
    name: str
    url: str
    tracks: list[Track] = field(default_factory=list)


@dataclass
class Discography:
    artist_id: int
    artist_name: str
    artist_url: str
    singles: list[Track] = field(default_factory=list)
    albums: list[Album] = field(default_factory=list)
    features: list[Track] = field(default_factory=list)
    albums_ok: bool = True  # False if the album lookup failed outright


# --------------------------------------------------------------------------- #
# HTTP client with retries + throttling                                       #
# --------------------------------------------------------------------------- #
class GeniusClient:
    def __init__(self, token: str):
        # Documented API (api.genius.com): needs the bearer token.
        self.api = requests.Session()
        self.api.headers.update(
            {
                "Authorization": f"Bearer {token}",
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
            }
        )
        # Undocumented web API (genius.com/api): must look like a browser and
        # must NOT carry the bearer token -- an unexpected Authorization header
        # gets the request blocked (403), which is what made albums come back
        # empty. It needs no auth at all.
        self.web = requests.Session()
        self.web.headers.update(
            {
                "User-Agent": BROWSER_UA,
                "Accept": "application/json",
                "Referer": "https://genius.com/",
            }
        )

    def _get_json(
        self, session: requests.Session, url: str, params: dict | None = None
    ) -> dict:
        """GET a URL on the given session and return parsed JSON, with retries."""
        last_err: Exception | None = None
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                resp = session.get(url, params=params, timeout=REQUEST_TIMEOUT)
                if resp.status_code == 401:
                    raise RuntimeError(
                        "401 Unauthorized -- the access token was rejected. "
                        "Check GENIUS_CLIENT_ID / GENIUS_CLIENT_SECRET in .env."
                    )
                if resp.status_code == 429 or resp.status_code >= 500:
                    raise requests.HTTPError(f"HTTP {resp.status_code}", response=resp)
                resp.raise_for_status()
                time.sleep(THROTTLE)
                return resp.json()
            except (requests.RequestException, ValueError) as err:
                last_err = err
                if attempt < MAX_RETRIES:
                    time.sleep(RETRY_BACKOFF * attempt)
                else:
                    break
        raise RuntimeError(f"Request failed after {MAX_RETRIES} tries: {url}\n{last_err}")

    def get_json(self, url: str, params: dict | None = None) -> dict:
        """Documented API request (with bearer token)."""
        return self._get_json(self.api, url, params)

    def web_get_json(self, url: str, params: dict | None = None) -> dict:
        """Undocumented web API request (browser-like, no token)."""
        return self._get_json(self.web, url, params)

    def _paginate(self, fetch, url: str, collection_key: str, extra_params=None):
        for page in range(1, MAX_PAGES + 1):
            params = {"per_page": PER_PAGE, "page": page}
            if extra_params:
                params.update(extra_params)
            body = fetch(url, params=params).get("response", {})
            items = body.get(collection_key) or []
            if not items:
                break
            yield from items
            if not body.get("next_page"):
                break

    def paginate(self, url: str, collection_key: str, extra_params: dict | None = None):
        """Paginate a documented API list endpoint."""
        yield from self._paginate(self.get_json, url, collection_key, extra_params)

    def web_paginate(self, url: str, collection_key: str, extra_params: dict | None = None):
        """Paginate an undocumented web API list endpoint."""
        yield from self._paginate(self.web_get_json, url, collection_key, extra_params)


# --------------------------------------------------------------------------- #
# Authentication                                                              #
# --------------------------------------------------------------------------- #
def fetch_access_token() -> str:
    """Return a usable token: GENIUS_ACCESS_TOKEN if set, otherwise one minted
    from GENIUS_CLIENT_ID / GENIUS_CLIENT_SECRET via the client_credentials grant."""
    if ACCESS_TOKEN:
        return ACCESS_TOKEN

    if not CLIENT_ID or not CLIENT_SECRET:
        raise RuntimeError(
            "Missing credentials. Set GENIUS_CLIENT_ID and GENIUS_CLIENT_SECRET "
            "(or GENIUS_ACCESS_TOKEN) in a .env file -- see .env.example."
        )

    basic = base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
    resp = requests.post(
        TOKEN_URL,
        headers={
            "Authorization": f"Basic {basic}",
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": USER_AGENT,
        },
        data={"grant_type": "client_credentials"},
        timeout=REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    token = resp.json().get("access_token")
    if not token:
        raise RuntimeError(f"No access_token in token response: {resp.text[:200]}")
    return token


# --------------------------------------------------------------------------- #
# Genius data helpers                                                         #
# --------------------------------------------------------------------------- #
# The numeric artist id can hide in a few places in the page HTML; try the most
# specific markers first, then fall back to a generic /artists/<id> reference.
_ARTIST_ID_PATTERNS = [
    re.compile(r"genius://artists/(\d+)"),          # app-link meta tags
    re.compile(r'"api_path"\s*:\s*"/artists/(\d+)"'),  # embedded preload JSON
    re.compile(r"/artists/(\d+)\b"),                # last-resort generic
]


def resolve_artist_id(ref: str) -> int:
    """Turn user input into a numeric artist id.

    Accepts a bare id, an api.genius.com/artists/<id> URL, or a normal
    (slug-based) artist page URL, which is fetched and scraped for the id.
    """
    ref = ref.strip()
    if ref.isdigit():
        return int(ref)

    m = re.search(r"api\.genius\.com/artists/(\d+)", ref)
    if m:
        return int(m.group(1))

    if not ref.startswith(("http://", "https://")):
        raise RuntimeError(
            "Expected a Genius artist URL (https://genius.com/artists/...) "
            "or a numeric artist id."
        )

    resp = requests.get(
        ref,
        headers={"User-Agent": BROWSER_UA, "Accept": "text/html"},
        timeout=REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    for pattern in _ARTIST_ID_PATTERNS:
        found = pattern.search(resp.text)
        if found:
            return int(found.group(1))
    raise RuntimeError(f"Could not find an artist id on that page: {ref}")


def get_artist(client: GeniusClient, artist_id: int) -> dict:
    """Confirm the id against the documented API and return {id, name, url}."""
    body = client.get_json(f"{API_BASE}/artists/{artist_id}").get("response", {})
    artist = body.get("artist")
    if not artist:
        raise RuntimeError(f"No artist found with id {artist_id}.")
    return {
        "id": artist["id"],
        "name": artist.get("name", ""),
        "url": artist.get("url", ""),
    }


_CYRILLIC_RE = re.compile(r"[\u0400-\u04FF\u0500-\u052F]")
_LATIN_RE = re.compile(r"[A-Za-z]")


def _has_cyrillic(text: str) -> bool:
    return bool(_CYRILLIC_RE.search(text))


def _has_latin(text: str) -> bool:
    return bool(_LATIN_RE.search(text))


def strip_title_translation(title: str) -> str:
    """Remove a trailing English translation gloss from a Cyrillic title.

    Only the last parenthetical is considered, and only when the title contains
    Cyrillic, that parenthetical is Latin (English), and the text before it is
    Cyrillic. A Cyrillic parenthetical is left intact (it is part of the title),
    and a trailing credit like "(prod. X)" is preserved via KEEP_PAREN_PREFIXES.
    """
    s = title.rstrip()
    if not s.endswith(")") or not _has_cyrillic(s):
        return title

    # Walk back from the final ")" to its matching "(" (depth handles nesting).
    depth = 0
    start = -1
    for i in range(len(s) - 1, -1, -1):
        if s[i] == ")":
            depth += 1
        elif s[i] == "(":
            depth -= 1
            if depth == 0:
                start = i
                break
    if start <= 0:  # unbalanced, or the parenthetical is the whole title
        return title

    inside = s[start + 1 : -1].strip()
    before = s[:start].rstrip()

    if not before or not _has_cyrillic(before):
        return title  # nothing Cyrillic precedes the parenthetical
    if _has_cyrillic(inside) or not _has_latin(inside):
        return title  # the parenthetical is not an English gloss
    if inside.lower().startswith(KEEP_PAREN_PREFIXES):
        return title  # a credit (prod./remix/...), not a translation

    return before


def _featured_ids(song: dict) -> set[int]:
    """IDs of the song's featured artists (empty if none)."""
    return {
        a.get("id")
        for a in (song.get("featured_artists") or [])
        if a.get("id") is not None
    }


def _is_technical_role(label: str) -> bool:
    low = label.lower()
    return any(kw in low for kw in TECHNICAL_ROLE_KEYWORDS)


def get_song_roles(client: GeniusClient, song_id: int, artist_id: int) -> list[str]:
    """All roles `artist_id` holds on a song, read from the full /songs/:id object.

    Combines featured_artists, writer_artists, producer_artists, and the
    labelled custom_performances (Lyricist, Mixing Engineer, Vocals, ...).
    Returns [] if the artist isn't credited (or the request fails).
    """
    song = get_song(client, song_id)
    if not song:
        return []

    def has(field_name: str) -> bool:
        return any(a.get("id") == artist_id for a in (song.get(field_name) or []))

    roles: list[str] = []
    if has("featured_artists"):
        roles.append("Featured")
    if has("writer_artists"):
        roles.append("Writer")
    if has("producer_artists"):
        roles.append("Producer")
    for perf in song.get("custom_performances") or []:
        if any(a.get("id") == artist_id for a in (perf.get("artists") or [])):
            label = (perf.get("label") or "").strip()
            if label and label not in roles:
                roles.append(label)
    return roles


def _song_to_track(song: dict) -> Track:
    feats = [a.get("name", "") for a in (song.get("featured_artists") or [])]
    title = song.get("title") or song.get("full_title", "") or "(untitled)"
    if STRIP_TITLE_TRANSLATIONS:
        title = strip_title_translation(title)
    return Track(
        song_id=song["id"],
        title=title,
        url=song.get("url", ""),
        primary_artist=song.get("primary_artist", {}).get("name", ""),
        featured_artists=feats,
        lyrics_state=song.get("lyrics_state") or "complete",
    )


def get_all_songs(client: GeniusClient, artist_id: int) -> list[dict]:
    """All songs Genius associates with the artist (as primary OR as feature)."""
    songs, seen = [], set()
    for song in client.paginate(
        f"{API_BASE}/artists/{artist_id}/songs", "songs", {"sort": SONG_SORT}
    ):
        if song["id"] not in seen:
            seen.add(song["id"])
            songs.append(song)
    return songs


def get_song(client: GeniusClient, song_id: int) -> dict:
    """Full song object from the documented /songs/:id endpoint ({} on failure)."""
    try:
        body = client.get_json(
            f"{API_BASE}/songs/{song_id}", params={"text_format": "plain"}
        ).get("response", {})
        return body.get("song") or {}
    except (RuntimeError, requests.RequestException) as err:
        print(f"    ! song {song_id} lookup failed: {err}", file=sys.stderr)
        return {}


def get_artist_albums(client: GeniusClient, artist_id: int) -> list[dict]:
    """Albums for the artist via the undocumented web API.

    Raises RuntimeError on a transport failure (so the caller can tell a real
    error apart from an artist who genuinely has no albums).
    """
    return list(
        client.web_paginate(f"{WEB_API_BASE}/artists/{artist_id}/albums", "albums")
    )


def get_album_tracks(client: GeniusClient, album_id: int) -> list[Track]:
    """Full track list of an album via the undocumented web API."""
    entries = client.web_paginate(f"{WEB_API_BASE}/albums/{album_id}/tracks", "tracks")
    return [_song_to_track(e["song"]) for e in entries if e.get("song")]


# --------------------------------------------------------------------------- #
# Assembly                                                                    #
# --------------------------------------------------------------------------- #
def build_discography(client: GeniusClient, artist: dict) -> Discography:
    artist_id = artist["id"]
    disco = Discography(artist_id, artist["name"], artist["url"])

    # 1) Every song Genius links to the artist, split into "own" vs
    #    "features & contributions". /artists/:id/songs also lists songs the
    #    artist only produced, wrote, or engineered, so what we keep depends on
    #    FEATURE_MODE. Featured performers are confirmed cheaply from the summary;
    #    other non-primary credits are re-checked against /songs/:id so a genuine
    #    writer/lyricist contribution is kept while mixing-only credits are dropped.
    print("  - fetching songs ...", file=sys.stderr)
    own_songs: dict[int, dict] = {}
    to_verify: list[dict] = []

    def add_feature(track: Track, roles: list[str]) -> None:
        track.roles = roles
        if not (SKIP_UNRELEASED and track.unreleased):
            disco.features.append(track)

    for song in get_all_songs(client, artist_id):
        if song.get("primary_artist", {}).get("id") == artist_id:
            own_songs[song["id"]] = song
        elif artist_id in _featured_ids(song):
            add_feature(_song_to_track(song), ["Featured"])
        elif FEATURE_MODE == "all":
            add_feature(_song_to_track(song), [])
        elif FEATURE_MODE == "creative":
            to_verify.append(song)  # needs a role lookup (below)
        # FEATURE_MODE == "featured_only": drop non-featured songs.

    # 1b) Resolve "creative" candidates via /songs/:id. Keep a song when the
    #     artist has any non-technical role (Writer, Lyricist, Producer, Vocals,
    #     ...); drop it when they appear only in technical roles (mixing/mastering).
    if to_verify:
        print(
            f"  - checking roles on {len(to_verify)} non-featured credit(s) ...",
            file=sys.stderr,
        )
        for song in to_verify:
            roles = get_song_roles(client, song["id"], artist_id)
            if any(not _is_technical_role(r) for r in roles):
                add_feature(_song_to_track(song), roles)

    # 2) Albums + their full track lists (undocumented endpoints).
    print("  - fetching albums ...", file=sys.stderr)
    album_song_ids: set[int] = set()
    try:
        for raw in get_artist_albums(client, artist_id):
            all_tracks = get_album_tracks(client, raw["id"])
            # Record every track's id (released or not) so album members are
            # never miscounted as singles, regardless of the skip setting.
            album_song_ids.update(t.song_id for t in all_tracks)
            shown = [t for t in all_tracks if not (SKIP_UNRELEASED and t.unreleased)]
            if SKIP_UNRELEASED and not shown:
                continue  # a fully-unreleased album disappears when skipping
            disco.albums.append(
                Album(
                    album_id=raw["id"],
                    name=raw.get("name", "(untitled album)"),
                    url=raw.get("url", ""),
                    tracks=shown,
                )
            )
    except (RuntimeError, requests.RequestException) as err:
        disco.albums_ok = False
        print(f"  ! Album lookup failed (undocumented endpoint): {err}", file=sys.stderr)

    # 3) Singles = the artist's own songs that appear on no listed album.
    #    (If the album endpoint was unavailable, every own song lands here.)
    disco.singles = [
        _song_to_track(s) for sid, s in own_songs.items() if sid not in album_song_ids
    ]
    if SKIP_UNRELEASED:
        disco.singles = [t for t in disco.singles if not t.unreleased]

    disco.singles.sort(key=lambda t: t.title.lower())
    disco.features.sort(key=lambda t: t.title.lower())
    disco.albums.sort(key=lambda a: a.name.lower())
    return disco


# --------------------------------------------------------------------------- #
# Output                                                                      #
# --------------------------------------------------------------------------- #
def _fmt(track: Track) -> str:
    feat = f"  (feat. {', '.join(track.featured_artists)})" if track.featured_artists else ""
    mark = "  [unreleased]" if track.unreleased else ""
    return f"{track.title}{feat}{mark}"


def print_report(disco: Discography) -> None:
    line = "=" * 70
    print(f"\n{line}")
    print(f"Discography for: {disco.artist_name}  (artist id {disco.artist_id})")
    if disco.artist_url:
        print(disco.artist_url)
    print(line)

    print(f"\n### SINGLE TRACKS ({len(disco.singles)})")
    if disco.singles:
        for t in disco.singles:
            print(f"  - {_fmt(t)}")
    else:
        print("  (none found)")

    total_album_tracks = sum(len(a.tracks) for a in disco.albums)
    print(f"\n### ALBUMS ({len(disco.albums)} albums, {total_album_tracks} tracks)")
    if disco.albums:
        for a in disco.albums:
            all_unreleased = a.tracks and all(t.unreleased for t in a.tracks)
            tag = "  (unreleased / snippets)" if all_unreleased else ""
            print(f"\n  {a.name}  [{len(a.tracks)} tracks]{tag}")
            if a.url:
                print(f"  {a.url}")
            for i, t in enumerate(a.tracks, 1):
                print(f"    {i:>2}. {_fmt(t)}")
    elif not disco.albums_ok:
        print("  (album lookup failed -- see the warning above)")
    else:
        print("  (none found)")

    header = "FEATURING TRACKS" if FEATURE_MODE == "featured_only" else "FEATURES & CONTRIBUTIONS"
    print(f"\n### {header} ({len(disco.features)})")
    if disco.features:
        for t in disco.features:
            roles = f"  [{', '.join(t.roles)}]" if t.roles else ""
            print(f"  - {_fmt(t)}{roles}  [primary: {t.primary_artist}]")
    else:
        print("  (none found)")

    if not SKIP_UNRELEASED and _has_unreleased(disco):
        print('\n(* "[unreleased]" = Genius lyrics_state "unreleased"; '
              "set SKIP_UNRELEASED=True to hide these.)")

    print(f"\n{line}\n")


def _has_unreleased(disco: Discography) -> bool:
    tracks = list(disco.singles) + list(disco.features)
    tracks += [t for a in disco.albums for t in a.tracks]
    return any(t.unreleased for t in tracks)


# --------------------------------------------------------------------------- #
# Entry point                                                                 #
# --------------------------------------------------------------------------- #
def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch an artist's Genius discography.")
    parser.add_argument(
        "artist",
        nargs="?",
        help="Genius artist URL (https://genius.com/artists/...) or numeric id.",
    )
    args = parser.parse_args()

    ref = args.artist or input("Genius artist URL (or id): ").strip()
    if not ref:
        print("No artist URL or id provided.", file=sys.stderr)
        return 2

    try:
        token = fetch_access_token()
        client = GeniusClient(token)

        print(f"Resolving artist from '{ref}' ...", file=sys.stderr)
        artist_id = resolve_artist_id(ref)
        artist = get_artist(client, artist_id)
        print(f"Artist: {artist['name']} (id {artist['id']})", file=sys.stderr)

        disco = build_discography(client, artist)
        print_report(disco)
        return 0
    except (RuntimeError, requests.RequestException) as err:
        print(f"Error: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())