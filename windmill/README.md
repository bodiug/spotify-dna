# Spotify DNA on Windmill

Run Spotify DNA on a schedule in [Windmill Cloud](https://app.windmill.dev/) instead of a local cron job. Everything lives in one Windmill folder, `f/spotify_dna`.

| File | Windmill path | Purpose |
| --- | --- | --- |
| `spotify_dna.py` | `f/spotify_dna/spotify_dna` | Fills the playlist |
| `signal_on_error.py` | `f/spotify_dna/signal_on_error` | Optional workspace error handler that sends a Signal message |

## What differs from `../spotify_dna.py`

The track selection code (search, albums, short-track skipping, weighting, playlist replacement) is copied unchanged. Only the parts that depend on running on a laptop are replaced:

| | Local script | Windmill script |
| --- | --- | --- |
| Login | Browser OAuth on first run, token in `~/.spotify-dna-cache` | Refresh token in a secret Windmill variable; no browser needed |
| Token rotation | Spotipy updates the cache file | A new refresh token is saved to the variable as soon as Spotify issues it, even if the next request fails |
| Expired login | Browser login on the next run | The job fails with "Spotify login expired or was revoked" and how to log in again |
| Credentials | `SPOTIPY_*` environment variables | Secret variables in `f/spotify_dna` |
| Album cache | `~/.spotify-dna-album-cache.json` | Windmill resource `f/spotify_dna/album_cache` (same format) |
| Options | `argparse` flags | Parameters of `main()`, shown as a form in Windmill |
| Rate limits (HTTP 429) | Stops immediately | Retries up to 3 times (Retry-After, or 30s, 60s, 120s; at most 10 minutes of waiting per run), then fails |
| Errors | Log message and `sys.exit(1)` | Exception with a short message without CLI flags, so the job is marked as failed and error handlers run |
| Output | Log lines | Log lines plus a JSON result: status, playlist URL, tracks added, API request counts |
| Scheduling | cron, usually with `--min-playlist-age-hours` | Windmill schedule; the age check is optional |

The retry on rate limits exists because Spotify sometimes answers the first request from Windmill Cloud's shared egress IPs with a 429, while a request a little later works. Development Mode quota errors and a Retry-After longer than 5 minutes are not retried. The retry wraps `spotify_call`, so the copied helpers stay unchanged.

Options that only tune Spotipy retries (`--retries`, `--status-retries`, `--backoff-factor`, `--status-forcelist`) and the cache file paths are not exposed; the defaults of the local script are used. `--quiet` is not needed, and `--verbose` becomes the `verbose` parameter.

## Setup

1. Run `../spotify_dna.py` locally once, so `~/.spotify-dna-cache` contains a refresh token.
2. Create a folder `spotify_dna` in your Windmill workspace.
3. Create three secret variables:
   - `f/spotify_dna/client_id`: your Spotify app client ID
   - `f/spotify_dna/client_secret`: your Spotify app client secret
   - `f/spotify_dna/refresh_token`: the `refresh_token` value from `~/.spotify-dna-cache`
4. Create a Python script at `f/spotify_dna/spotify_dna` with the contents of `spotify_dna.py`. Windmill installs `spotipy` automatically.
5. Optionally upload your existing album cache: create a resource `f/spotify_dna/album_cache` of type `state` with the contents of `~/.spotify-dna-album-cache.json`. Without it, the cache is built on the first run.
6. Add a schedule, for example every day at 06:00 with `max_tracks: 100` and `track_source: albums`.

The album cache keys include the market, so keep `market` the same as locally if you upload an existing cache.

If you also keep the local cron job, both will replace the same playlist. Disable one of them.

## When the Spotify login expires

Spotify revokes a refresh token when you change your password, remove the app's access, or after long inactivity. The run then fails with `Spotify login expired or was revoked`. To fix it, run `../spotify_dna.py` locally (it opens the browser login) and copy the new `refresh_token` from `~/.spotify-dna-cache` to `f/spotify_dna/refresh_token`. If Spotify issued a new refresh token but saving it to Windmill failed, the run says so; log in again in that case too.

## Error notifications via Signal

Windmill Cloud has no built-in email error handler, so `signal_on_error.py` sends failures to Signal through [CallMeBot](https://www.callmebot.com/?p=5154), a free third-party service. Messages contain only the script path, a short error message and a link to the failed run.

1. Send "I allow callmebot to send me messages" to the CallMeBot Signal number and note the API key from the reply.
2. Create secret variables `f/spotify_dna/callmebot_apikey` and `f/spotify_dna/signal_phone`. Use your phone number with country code, or the Signal UUID if your number is hidden in Signal's privacy settings. With a hidden number, CallMeBot answers requests that use your phone number with `Trying to access array offset on value of type null`.
3. Share both variables and the script read-only with the `g/error_handler` group.
4. In Workspace settings → Error handler, choose the script `f/spotify_dna/signal_on_error`.

## Usage

Windmill counts one execution per job plus one per extra second of compute. A daily run with 100 tracks in albums mode takes about 15 to 25 seconds, so roughly 550 executions per month.
