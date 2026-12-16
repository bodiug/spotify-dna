"""
Spotify DNA for Windmill: create a playlist with an artist-by-artist shuffle.

Windmill port of ../spotify_dna.py. The track selection helpers are copied
unchanged; only authentication (refresh token in a Windmill variable), the
album cache (Windmill state) and the entrypoint differ.

Required secret variables in Windmill:
  f/spotify_dna/client_id
  f/spotify_dna/client_secret
  f/spotify_dna/refresh_token  (rewritten when Spotify rotates it)
"""

import argparse
import asyncio
from collections import Counter
from datetime import datetime, timezone
import json
import logging
import os
import random
from pathlib import Path
import sys
import threading
import time

from typing import Literal, Optional

import spotipy  # pin: spotipy==2.26.0
from spotipy.cache_handler import MemoryCacheHandler
from spotipy.exceptions import SpotifyException
from spotipy.oauth2 import SpotifyOAuth, SpotifyOauthError
import wmill


logger = logging.getLogger(__name__)

SCOPES = (
    "user-follow-read "
    "playlist-read-private "
    "playlist-read-collaborative "
    "playlist-modify-private "
    "playlist-modify-public"
)
REQUIRED_ENV_VARS = (
    "SPOTIPY_CLIENT_ID",
    "SPOTIPY_CLIENT_SECRET",
    "SPOTIPY_REDIRECT_URI",
)
DEFAULT_STATUS_FORCELIST = "500,502,503,504"
MIN_TRACK_DURATION_MS = 120_000
MAX_TRACK_DURATION_MS = 600_000
api_request_counts = Counter()
api_request_counts_lock = threading.Lock()


def record_api_request(endpoint):
    """
    Records one high-level Spotipy API request.
    """
    with api_request_counts_lock:
        api_request_counts[endpoint] += 1


def log_api_request_summary():
    """
    Logs counted Spotify API requests by endpoint.

    Logged at warning level so it still appears in --quiet mode when it is
    printed alongside an error.
    """
    with api_request_counts_lock:
        counts = api_request_counts.copy()

    if not counts:
        logger.warning("Spotify API requests: 0")
        return

    total = sum(counts.values())
    logger.warning("Spotify API requests:")
    for endpoint, count in sorted(counts.items()):
        logger.warning(f"  {count:>3}  {endpoint}")
    logger.warning(f"  {total:>3}  total")


def parse_status_forcelist(value):
    """
    Parses a comma-separated list of HTTP status codes for Spotipy retries.
    """
    try:
        return tuple(int(code.strip()) for code in value.split(",") if code.strip())
    except ValueError as e:
        raise argparse.ArgumentTypeError(
            "--status-forcelist must be a comma-separated list of HTTP status codes"
        ) from e


def is_spotify_rate_limit_error(error):
    """
    Returns True when Spotipy raised a Spotify 429 rate-limit error.
    """
    return isinstance(error, SpotifyException) and error.http_status == 429


def is_spotify_quota_error(error):
    """
    Returns True when Spotify reports Development Mode quota exhaustion.
    """
    return is_spotify_rate_limit_error(error) and error.reason == "QUOTA_EXCEEDED"


def format_retry_after(headers):
    """
    Formats Spotify's Retry-After header, if present.
    """
    if not headers:
        return None

    retry_after = headers.get("Retry-After")
    if not retry_after:
        return None

    try:
        seconds = int(retry_after)
    except ValueError:
        return f"{retry_after} seconds"

    if seconds < 60:
        return f"{seconds} seconds"

    minutes, remaining_seconds = divmod(seconds, 60)
    hours, remaining_minutes = divmod(minutes, 60)
    if hours:
        return f"{seconds} seconds (~{hours}h {remaining_minutes}m)"
    return f"{seconds} seconds (~{minutes}m {remaining_seconds}s)"


def format_rate_limit_error(error):
    """
    Formats a concise Spotify rate-limit message.
    """
    endpoint = getattr(error, "spotify_dna_endpoint", None)
    endpoint_context = f" on {endpoint}" if endpoint else ""
    retry_after = format_retry_after(error.headers)
    if is_spotify_quota_error(error):
        reset_context = f"\nRetry after: {retry_after}." if retry_after else ""
        return (
            f"\nSpotify Development Mode quota exceeded{endpoint_context}."
            f"{reset_context} See README for quota details."
        )

    if retry_after:
        return (
            f"Spotify rate limit reached{endpoint_context}. Stopping instead of waiting "
            f"{retry_after}. Try again later or lower --max-tracks."
        )
    return f"Spotify rate limit reached{endpoint_context}. Stopping. Try again later or lower --max-tracks."


def exit_after_rate_limit(error):
    """
    Logs a Spotify 429 with request counts and exits.
    """
    logger.error(format_rate_limit_error(error))
    logger.warning("")
    log_api_request_summary()
    sys.exit(1)


def format_spotify_api_error(error):
    """
    Formats a concise non-rate-limit Spotify API error.
    """
    endpoint = getattr(error, "spotify_dna_endpoint", None)
    endpoint_context = f" on {endpoint}" if endpoint else ""
    reason = f" Reason: {error.reason}." if error.reason else ""
    return (
        f"Spotify API error{endpoint_context}: HTTP {error.http_status}. "
        f"{error.msg}{reason}"
    )


def exit_after_spotify_api_error(error):
    """
    Logs a Spotify API error with request counts and exits.
    """
    logger.error(format_spotify_api_error(error))
    logger.warning("")
    log_api_request_summary()
    sys.exit(1)


def spotify_call(endpoint, func, *args, context=None, **kwargs):
    """
    Calls Spotipy and preserves endpoint context on Spotify exceptions.
    """
    record_api_request(endpoint)
    try:
        return func(*args, **kwargs)
    except SpotifyException as e:
        e.spotify_dna_endpoint = f"{endpoint} ({context})" if context else endpoint
        raise


def fetch_artist_album_page(spotify, artist_id, market="US", offset=0, limit=10, artist_name=None):
    """
    Fetches one album or single page for an artist.
    """
    return spotify_call(
        "GET /v1/artists/{artist_id}/albums",
        spotify.artist_albums,
        artist_id,
        context=artist_name,
        include_groups="album,single",
        country=market,
        limit=limit,
        offset=offset,
    )


def load_album_cache(path):
    """
    Loads the cached per-artist album list, if present and readable.
    """
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_album_cache(path, cache):
    """
    Writes the per-artist album list cache to disk.
    """
    try:
        with open(path, "w") as f:
            json.dump(cache, f)
    except OSError as e:
        logger.debug(f"Couldn't write album cache: {e}")


def get_cached_artist_albums(spotify, artist, market, cache, cache_lock, ttl_days, cache_stats=None):
    """
    Returns an artist's albums/singles, from cache when fresh enough.

    Caching only the album list (not which track gets picked) keeps track
    selection random on every run while skipping the artist_albums request
    for artists already seen within `ttl_days`.
    """
    key = f"{artist['id']}:{market}"
    caching_enabled = cache is not None and ttl_days > 0

    if caching_enabled:
        with cache_lock:
            entry = cache.get(key)
            fresh = entry and (time.time() - entry.get("fetched_at", 0)) < ttl_days * 86400
            if fresh and cache_stats is not None:
                cache_stats["hits"] += 1
        if fresh:
            return entry["albums"]

    album_page = fetch_artist_album_page(
        spotify,
        artist["id"],
        market=market,
        artist_name=artist.get("name"),
    )
    albums = [
        {"id": album["id"], "name": album.get("name")}
        for album in album_page.get("items", [])
        if album.get("id")
    ]

    if caching_enabled:
        with cache_lock:
            if cache_stats is not None:
                cache_stats["misses"] += 1
            cache[key] = {"fetched_at": time.time(), "albums": albums}

    return albums


def pick_random_artist_album(albums, tried_album_ids=None):
    """
    Picks one random album or single from an already-fetched album page.

    Args:
        albums (list): Album or single items.
        tried_album_ids (set): Album IDs already attempted for this artist.

    Returns:
        A Spotify album dict, or None if none could be found.
    """
    tried_album_ids = tried_album_ids if tried_album_ids is not None else set()
    available_albums = [
        album
        for album in albums
        if album.get("id") and album.get("id") not in tried_album_ids
    ]
    if not available_albums:
        return None

    album = random.choice(available_albums)
    tried_album_ids.add(album["id"])
    return album


def fetch_album_tracks(spotify, album_id, artist_id, market="NL", limit=50, album_name=None):
    """
    Fetches tracks from an album that include the requested artist.

    Args:
        spotify: The authenticated Spotipy client.
        album_id (str): Spotify album ID.
        artist_id (str): Spotify artist ID.
        market (str): ISO 3166-1 alpha-2 country code for track availability.
        limit (int): Page size for each request.

    Returns:
        A list of Spotify track dicts.
    """
    tracks = []
    offset = 0

    while True:
        result = spotify_call(
            "GET /v1/albums/{album_id}/tracks",
            spotify.album_tracks,
            album_id,
            context=album_name,
            limit=limit,
            offset=offset,
            market=market,
        )
        items = result.get("items", [])
        tracks.extend(
            track
            for track in items
            if any(track_artist.get("id") == artist_id for track_artist in track.get("artists", []))
        )

        if not result.get("next"):
            break
        offset += limit

    return tracks


def has_suitable_duration(track):
    """
    Tells whether a track is neither too short nor too long for the playlist.
    """
    duration_ms = track.get("duration_ms") or 0
    return MIN_TRACK_DURATION_MS <= duration_ms <= MAX_TRACK_DURATION_MS


def weighted_sample_without_replacement(items, weights, count):
    """
    Picks `count` items at random without replacement, weighted by `weights`.
    """
    items = list(items)
    weights = [max(weight, 1e-9) for weight in weights]
    chosen = []

    for _ in range(min(count, len(items))):
        pick = random.uniform(0, sum(weights))
        cumulative = 0.0
        for index, weight in enumerate(weights):
            cumulative += weight
            if cumulative >= pick:
                chosen.append(items.pop(index))
                weights.pop(index)
                break

    return chosen


def search_artist_tracks(spotify, artist, count=1, market="US", limit=10):
    """
    Searches tracks by artist name and keeps only exact artist ID matches.

    Less popular tracks are weighted higher, so results skew toward deep cuts
    over the artist's most popular hits.
    """
    artist_name = artist.get("name", "")
    tracks = []
    offset = 0
    while True:
        result = spotify_call(
            "GET /v1/search",
            spotify.search,
            q=f'artist:"{artist_name}"',
            type="track",
            market=market,
            limit=limit,
            offset=offset,
            context=artist_name,
        )
        page = result.get("tracks", {})
        items = page.get("items", [])
        tracks.extend(
            track for track in items
            if has_suitable_duration(track)
            and any(a.get("id") == artist["id"] for a in track.get("artists", []))
        )
        if len(tracks) >= count or not items or not page.get("next"):
            break
        offset += limit
    weights = [max(1, 101 - track.get("popularity", 50)) for track in tracks]
    return weighted_sample_without_replacement(tracks, weights, count)


def choose_random_artist_tracks(
    spotify,
    artist,
    count=1,
    market="US",
    album_attempts=3,
    track_source="search",
    search_results=10,
    album_cache=None,
    album_cache_lock=None,
    album_cache_ttl_days=30,
    album_cache_stats=None,
):
    """
    Chooses random tracks from random albums or singles by an artist.

    Args:
        spotify: The authenticated Spotipy client.
        artist: A Spotify artist dict.
        count (int): The number of random tracks to get.
        market (str): ISO 3166-1 alpha-2 country code for track availability.
        album_attempts (int): Maximum random albums or singles to try.
        track_source (str): Whether to find tracks using search or albums.
        search_results (int): Search results to request per artist.
        album_cache (dict): Shared cache of per-artist album lists.
        album_cache_lock (threading.Lock): Lock guarding `album_cache`.
        album_cache_ttl_days (int): How long a cached album list stays fresh.
        album_cache_stats (dict): Shared hit/miss counters for `album_cache`.

    Returns:
        A list of random Spotify track dicts.
    """
    if track_source == "search":
        return search_artist_tracks(
            spotify,
            artist,
            count=count,
            market=market,
            limit=search_results,
        )

    selected_tracks = []
    seen_track_ids = set()
    tried_album_ids = set()
    albums = get_cached_artist_albums(
        spotify,
        artist,
        market,
        album_cache,
        album_cache_lock,
        album_cache_ttl_days,
        album_cache_stats,
    )

    attempts = 0
    while attempts < album_attempts:
        album = pick_random_artist_album(albums, tried_album_ids=tried_album_ids)
        if not album:
            break

        tracks = fetch_album_tracks(
            spotify,
            album["id"],
            artist["id"],
            market=market,
            album_name=album.get("name"),
        )
        eligible_tracks = [
            track for track in tracks
            if has_suitable_duration(track)
        ]
        # A release containing only too short or too long tracks must not use up the attempt
        # budget: try another unvisited release for the same artist instead.
        if tracks and not eligible_tracks:
            continue
        attempts += 1
        tracks = eligible_tracks
        random.shuffle(tracks)

        for track in tracks:
            track_id = track.get("id")
            if not track_id or track_id in seen_track_ids:
                continue

            seen_track_ids.add(track_id)
            selected_tracks.append(track)
            if len(selected_tracks) >= count:
                return selected_tracks

    return selected_tracks


async def get_random_artist_tracks(
    spotify,
    artist,
    count=1,
    market="US",
    album_attempts=3,
    track_source="search",
    search_results=10,
    album_cache=None,
    album_cache_lock=None,
    album_cache_ttl_days=30,
    album_cache_stats=None,
):
    """
    Fetches a number of random tracks for a given artist asynchronously.
    """
    try:
        return await asyncio.to_thread(
            choose_random_artist_tracks,
            spotify,
            artist,
            count,
            market,
            album_attempts,
            track_source,
            search_results,
            album_cache,
            album_cache_lock,
            album_cache_ttl_days,
            album_cache_stats,
        )
    except Exception as e:
        if isinstance(e, SpotifyException):
            raise
        logger.error(f"Couldn't get tracks for {artist.get('name', 'unknown')}: {e}")
        return []


def fetch_all_followed_artists(spotify, limit=50):
    """
    Fetches all artists followed by the current Spotify user.

    Args:
        spotify: The authenticated Spotipy client.
        limit (int): Page size for each request.

    Returns:
        A list of Spotify artist dicts.
    """
    artists = []
    after = None

    while True:
        result = spotify_call(
            "GET /v1/me/following",
            spotify.current_user_followed_artists,
            limit=limit,
            after=after,
        )
        page = result.get("artists", {})
        items = page.get("items", [])
        artists.extend(items)

        after = page.get("cursors", {}).get("after")
        if not after or not items:
            break

    return artists


def get_or_create_playlist(spotify, user_id, name, description, public=False):
    """
    Gets an existing playlist by name or creates a new one.

    Args:
        spotify: The authenticated Spotipy client.
        user_id (str): Spotify user ID.
        name (str): The name of the playlist.
        description (str): The description for a new playlist.
        public (bool): Whether a newly-created playlist should be public.

    Returns:
        A tuple containing the playlist dict and a boolean indicating if it existed.
    """
    offset = 0
    limit = 50

    while True:
        result = spotify_call(
            "GET /v1/me/playlists",
            spotify.current_user_playlists,
            limit=limit,
            offset=offset,
        )
        playlists = result.get("items", [])
        for playlist in playlists:
            if playlist.get("name") == name and playlist.get("owner", {}).get("id") == user_id:
                logger.debug(f"Found existing playlist: {name}")
                return playlist, True

        if not result.get("next"):
            break
        offset += limit

    logger.debug(f"Creating new playlist: {name}")
    playlist = spotify_call(
        "POST /v1/users/{user_id}/playlists",
        spotify.current_user_playlist_create,
        context=name,
        name=name,
        public=public,
        description=description,
    )
    return playlist, False


def get_playlist_age_hours(spotify, playlist_id):
    """
    Returns hours since the playlist's tracks were last added, or None if
    the playlist has no tracks yet.
    """
    result = spotify_call(
        "GET /v1/playlists/{playlist_id}/tracks",
        spotify.playlist_items,
        playlist_id,
        fields="items(added_at)",
        limit=1,
    )
    items = result.get("items", [])
    added_at = items[0].get("added_at") if items else None
    if not added_at:
        return None

    added_at_dt = datetime.fromisoformat(added_at.replace("Z", "+00:00"))
    return (datetime.now(timezone.utc) - added_at_dt).total_seconds() / 3600


def replace_playlist_tracks(spotify, playlist_id, track_uris):
    """
    Replaces playlist contents, adding tracks in Spotify's 100-item batches.
    """
    first_batch = track_uris[:100]
    spotify_call(
        "PUT /v1/playlists/{playlist_id}/tracks",
        spotify.playlist_replace_items,
        playlist_id,
        first_batch,
    )

    for index in range(100, len(track_uris), 100):
        spotify_call(
            "POST /v1/playlists/{playlist_id}/tracks",
            spotify.playlist_add_items,
            playlist_id,
            track_uris[index:index + 100],
        )


VARIABLE_FOLDER = "f/spotify_dna"
CLIENT_ID_VARIABLE = f"{VARIABLE_FOLDER}/client_id"
CLIENT_SECRET_VARIABLE = f"{VARIABLE_FOLDER}/client_secret"
REFRESH_TOKEN_VARIABLE = f"{VARIABLE_FOLDER}/refresh_token"
ALBUM_CACHE_STATE_PATH = f"{VARIABLE_FOLDER}/album_cache"
UNUSED_REDIRECT_URI = "http://127.0.0.1:8888/callback"


class SpotifyDnaError(RuntimeError):
    """Raised instead of sys.exit so Windmill marks the job as failed."""


# Spotify sometimes answers with a 429 on the very first request from Windmill
# Cloud's shared egress IPs and works again shortly after. Retry rate-limited
# calls a few times instead of failing the scheduled run straight away.
RATE_LIMIT_WAITS_SECONDS = (30, 60, 120)
MAX_RETRY_AFTER_SECONDS = 300
RATE_LIMIT_WAIT_BUDGET_SECONDS = 600
rate_limit_wait_lock = threading.Lock()
rate_limit_waited_seconds = 0

_spotify_call_without_retry = spotify_call


def retry_after_seconds(headers):
    try:
        return int((headers or {}).get("Retry-After"))
    except (TypeError, ValueError):
        return None


def reserve_rate_limit_wait(seconds):
    """Claims wait time from the per-run budget; False when it is used up."""
    global rate_limit_waited_seconds
    with rate_limit_wait_lock:
        if rate_limit_waited_seconds + seconds > RATE_LIMIT_WAIT_BUDGET_SECONDS:
            return False
        rate_limit_waited_seconds += seconds
        return True


def spotify_call(endpoint, func, *args, context=None, **kwargs):
    """
    Wraps the shared spotify_call with retries on Spotify 429 responses.

    Uses Retry-After when Spotify sends it, otherwise 30s, 60s and 120s.
    Development Mode quota errors and long Retry-After values are not retried.
    The helpers above look up spotify_call at call time, so they use this one.
    """
    attempts = len(RATE_LIMIT_WAITS_SECONDS)
    waited = 0
    for attempt in range(attempts + 1):
        try:
            return _spotify_call_without_retry(endpoint, func, *args, context=context, **kwargs)
        except SpotifyException as e:
            e.spotify_dna_retries = attempt
            e.spotify_dna_waited_seconds = waited
            if (
                attempt == attempts
                or not is_spotify_rate_limit_error(e)
                or is_spotify_quota_error(e)
            ):
                raise
            wait = retry_after_seconds(e.headers) or RATE_LIMIT_WAITS_SECONDS[attempt]
            if wait > MAX_RETRY_AFTER_SECONDS or not reserve_rate_limit_wait(wait):
                raise
            waited += wait
            logger.warning(
                f"Spotify rate limit on {endpoint}; retry {attempt + 1}/{attempts} in {wait}s"
            )
            time.sleep(wait)


def spotify_error_message(error):
    """
    Formats a Spotify error for the Windmill job result and error handlers.

    The local script's messages mention CLI flags; these do not.
    """
    endpoint = getattr(error, "spotify_dna_endpoint", None) or "Spotify API"
    retry_after = format_retry_after(error.headers)
    retry_hint = f" Spotify asks to wait {retry_after}." if retry_after else ""

    if is_spotify_quota_error(error):
        return f"Spotify Development Mode quota exceeded ({endpoint}).{retry_hint}"

    if is_spotify_rate_limit_error(error):
        retries = getattr(error, "spotify_dna_retries", 0)
        waited = getattr(error, "spotify_dna_waited_seconds", 0)
        tried = f", also after {retries} retries ({waited}s waited)" if retries else ""
        return f"Spotify rate limit (HTTP 429) on {endpoint}{tried}.{retry_hint} The next run will try again."

    reason = f" ({error.reason})" if error.reason else ""
    # Spotipy formats msg as "<url>:\n <message>"; keep only the message.
    lines = [line.strip() for line in (error.msg or "").splitlines() if line.strip()]
    message = lines[-1] if lines else ""
    return f"Spotify error HTTP {error.http_status} on {endpoint}{reason}: {message}".rstrip(": ")


class RefreshTokenSaveError(SpotifyDnaError):
    """Spotify issued a new refresh token, but it could not be saved."""


class WindmillTokenCache(MemoryCacheHandler):
    """
    Keeps Spotipy's token in memory and saves a rotated refresh token to
    Windmill as soon as Spotify issues it, even if the next request fails.
    """

    def __init__(self, refresh_token):
        super().__init__(token_info={
            "access_token": "",
            "token_type": "Bearer",
            "expires_in": 0,
            "expires_at": 0,
            "refresh_token": refresh_token,
            "scope": SCOPES,
        })
        self.saved_refresh_token = refresh_token

    def save_token_to_cache(self, token_info):
        super().save_token_to_cache(token_info)
        new_refresh_token = (token_info or {}).get("refresh_token")
        if not new_refresh_token or new_refresh_token == self.saved_refresh_token:
            return
        try:
            wmill.set_variable(REFRESH_TOKEN_VARIABLE, new_refresh_token, is_secret=True)
        except Exception as e:
            raise RefreshTokenSaveError(
                f"Spotify issued a new refresh token, but saving it to {REFRESH_TOKEN_VARIABLE} "
                f"failed ({e}). The stored token may no longer work: log in again."
            ) from e
        self.saved_refresh_token = new_refresh_token
        logger.info("Spotify issued a new refresh token; saved it to Windmill.")


def build_spotify_client(requests_timeout):
    """
    Builds a Spotipy client from the refresh token stored in Windmill.

    Spotipy refreshes the access token on the first call; WindmillTokenCache
    saves a rotated refresh token right away.
    """
    auth_manager = SpotifyOAuth(
        client_id=wmill.get_variable(CLIENT_ID_VARIABLE),
        client_secret=wmill.get_variable(CLIENT_SECRET_VARIABLE),
        redirect_uri=UNUSED_REDIRECT_URI,
        scope=SCOPES,
        cache_handler=WindmillTokenCache(wmill.get_variable(REFRESH_TOKEN_VARIABLE)),
        open_browser=False,
    )
    return spotipy.Spotify(
        auth_manager=auth_manager,
        requests_timeout=requests_timeout,
        retries=0,
        status_retries=0,
        backoff_factor=0.3,
        status_forcelist=parse_status_forcelist(DEFAULT_STATUS_FORCELIST),
    )


RELOGIN_HINT = (
    "Log in again: run spotify_dna.py locally and copy refresh_token from "
    f"~/.spotify-dna-cache to {REFRESH_TOKEN_VARIABLE}."
)


def oauth_error_message(error):
    """Explains token refresh failures from Spotify's accounts service."""
    code = getattr(error, "error", None)
    description = getattr(error, "error_description", None)
    detail = f" ({description})" if description else ""
    if code == "invalid_grant":
        return f"Spotify login expired or was revoked{detail}. {RELOGIN_HINT}"
    if code == "invalid_client":
        return (
            f"Spotify rejected the app credentials{detail}. Check "
            f"{CLIENT_ID_VARIABLE} and {CLIENT_SECRET_VARIABLE}."
        )
    return f"Spotify login failed: {code or error}{detail}. {RELOGIN_HINT}"


def load_album_cache_state():
    try:
        return wmill.get_state(ALBUM_CACHE_STATE_PATH) or {}
    except Exception as e:
        logger.debug(f"Couldn't load album cache state: {e}")
        return {}


def save_album_cache_state(cache):
    try:
        wmill.set_state(cache, ALBUM_CACHE_STATE_PATH)
    except Exception as e:
        logger.warning(f"Couldn't save album cache state: {e}")


def api_request_summary():
    with api_request_counts_lock:
        counts = dict(api_request_counts)
    return {"total": sum(counts.values()), "by_endpoint": counts}


async def run(
    playlist_name,
    max_tracks,
    tracks_per_artist,
    market,
    track_source,
    album_attempts,
    search_results,
    album_cache_ttl_days,
    min_playlist_age_hours,
    concurrency,
    requests_timeout,
    public,
):
    global rate_limit_waited_seconds
    with api_request_counts_lock:
        api_request_counts.clear()
    with rate_limit_wait_lock:
        rate_limit_waited_seconds = 0

    logger.info("Authenticating with Spotify...")
    spotify = build_spotify_client(requests_timeout)
    try:
        user = await asyncio.to_thread(spotify_call, "GET /v1/me", spotify.current_user)
    except SpotifyDnaError:
        raise
    except SpotifyOauthError as e:
        raise SpotifyDnaError(oauth_error_message(e)) from e
    except SpotifyException as e:
        raise SpotifyDnaError(spotify_error_message(e)) from e
    except Exception as e:
        raise SpotifyDnaError(f"Spotify login failed: {e}") from e

    user_id = user["id"]
    logger.info(f"Authenticated as: {user.get('display_name') or user_id}")
    description = (
        "A playlist generated by Spotify DNA: an artist-by-artist shuffle of my "
        "followed artists."
    )

    try:
        playlist, exists = await asyncio.to_thread(
            get_or_create_playlist, spotify, user_id, playlist_name, description, public
        )
        logger.info(f"{'Using existing playlist' if exists else 'Created playlist'}: {playlist['name']}")

        if exists and min_playlist_age_hours is not None:
            age_hours = await asyncio.to_thread(get_playlist_age_hours, spotify, playlist["id"])
            if age_hours is not None and age_hours < min_playlist_age_hours:
                logger.info(
                    f"Playlist was last updated {age_hours:.1f}h ago "
                    f"(< {min_playlist_age_hours}h). Skipping."
                )
                return {
                    "status": "skipped",
                    "playlist": playlist["name"],
                    "playlist_age_hours": round(age_hours, 1),
                    "api_requests": api_request_summary(),
                }

        logger.info("Fetching followed artists...")
        followed_artists = await asyncio.to_thread(fetch_all_followed_artists, spotify)
    except SpotifyException as e:
        raise SpotifyDnaError(spotify_error_message(e)) from e

    if not followed_artists:
        raise SpotifyDnaError("No followed artists found")

    logger.info(f"Found {len(followed_artists)} followed artists")
    random.shuffle(followed_artists)
    if max_tracks:
        num_artists = (max_tracks + tracks_per_artist - 1) // tracks_per_artist
        followed_artists = followed_artists[:num_artists]

    album_cache = {}
    album_cache_lock = threading.Lock()
    album_cache_stats = {"hits": 0, "misses": 0}
    if track_source == "albums" and album_cache_ttl_days > 0:
        album_cache = await asyncio.to_thread(load_album_cache_state)
        logger.info(f"Album cache: {len(album_cache)} artist(s) loaded from Windmill state")

    logger.info(
        f"Finding up to {len(followed_artists) * tracks_per_artist} track(s) across "
        f"{len(followed_artists)} artist(s) (source {track_source}, concurrency {concurrency})"
    )

    pending_tasks = set()
    artist_iterator = iter(followed_artists)

    def schedule_next_artist():
        try:
            artist = next(artist_iterator)
        except StopIteration:
            return
        pending_tasks.add(asyncio.create_task(get_random_artist_tracks(
            spotify,
            artist,
            tracks_per_artist,
            market,
            album_attempts,
            track_source,
            search_results,
            album_cache,
            album_cache_lock,
            album_cache_ttl_days,
            album_cache_stats,
        )))

    for _ in range(min(concurrency, len(followed_artists))):
        schedule_next_artist()

    all_tracks = []
    spotify_error = None
    try:
        while pending_tasks:
            done_tasks, pending_tasks = await asyncio.wait(
                pending_tasks, return_when=asyncio.FIRST_COMPLETED
            )
            for future in done_tasks:
                for track in await future:
                    all_tracks.append(track)
                    artists = ", ".join(artist["name"] for artist in track.get("artists", []))
                    logger.debug(f"Found '{track['name']}' by {artists}")
                schedule_next_artist()
    except SpotifyException as e:
        for task in pending_tasks:
            task.cancel()
        await asyncio.gather(*pending_tasks, return_exceptions=True)
        spotify_error = e

    if track_source == "albums" and album_cache_ttl_days > 0:
        logger.info(
            f"Album cache: {album_cache_stats['hits']} hit(s), "
            f"{album_cache_stats['misses']} miss(es)"
        )
        await asyncio.to_thread(save_album_cache_state, album_cache)

    if spotify_error is not None:
        raise SpotifyDnaError(spotify_error_message(spotify_error)) from spotify_error

    random.shuffle(all_tracks)
    if max_tracks:
        all_tracks = all_tracks[:max_tracks]

    if not all_tracks:
        logger.info("No tracks found to add to the playlist.")
        return {
            "status": "no_tracks",
            "playlist": playlist["name"],
            "api_requests": api_request_summary(),
        }

    track_uris = [track["uri"] for track in all_tracks]
    logger.info(f"Adding {len(track_uris)} tracks to playlist '{playlist['name']}'...")
    try:
        await asyncio.to_thread(replace_playlist_tracks, spotify, playlist["id"], track_uris)
    except SpotifyException as e:
        raise SpotifyDnaError(spotify_error_message(e)) from e
    logger.info(f"Done! Added {len(track_uris)} tracks to playlist '{playlist['name']}'")

    return {
        "status": "updated",
        "playlist": playlist["name"],
        "playlist_url": playlist.get("external_urls", {}).get("spotify"),
        "created": not exists,
        "tracks_added": len(track_uris),
        "artists_used": len(followed_artists),
        "api_requests": api_request_summary(),
    }


def main(
    playlist_name: str = "Spotify DNA",
    max_tracks: Optional[int] = None,
    tracks_per_artist: int = 1,
    market: str = "US",
    track_source: Literal["search", "albums"] = "search",
    album_attempts: int = 1,
    search_results: int = 10,
    album_cache_ttl_days: int = 30,
    min_playlist_age_hours: Optional[float] = None,
    concurrency: int = 1,
    requests_timeout: float = 5,
    public: bool = False,
    verbose: bool = False,
):
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout, force=True)
    logging.getLogger("spotipy").setLevel(logging.CRITICAL)
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)

    checks = [
        (tracks_per_artist >= 1, "tracks_per_artist must be at least 1"),
        (max_tracks is None or max_tracks >= 1, "max_tracks must be at least 1"),
        (min_playlist_age_hours is None or min_playlist_age_hours >= 0, "min_playlist_age_hours must be at least 0"),
        (album_attempts >= 1, "album_attempts must be at least 1"),
        (1 <= search_results <= 10, "search_results must be between 1 and 10"),
        (album_cache_ttl_days >= 0, "album_cache_ttl_days must be at least 0"),
        (concurrency >= 1, "concurrency must be at least 1"),
        (requests_timeout > 0, "requests_timeout must be greater than 0"),
    ]
    for ok, message in checks:
        if not ok:
            raise ValueError(message)

    return asyncio.run(run(
        playlist_name=playlist_name,
        max_tracks=max_tracks,
        tracks_per_artist=tracks_per_artist,
        market=market,
        track_source=track_source,
        album_attempts=album_attempts,
        search_results=search_results,
        album_cache_ttl_days=album_cache_ttl_days,
        min_playlist_age_hours=min_playlist_age_hours,
        concurrency=concurrency,
        requests_timeout=requests_timeout,
        public=public,
    ))
