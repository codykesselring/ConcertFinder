# Plan: Concert Discovery Agent

**Goal:** A scheduled job that (1) alerts me when artists I listen to play nearby, (2) suggests nearby artists I don't listen to but would likely enjoy, and (3) builds a personalized Spotify playlist from them.

## Decisions (confirmed)
- Location: Seattle, WA (47.6062, -122.3321). Radius: 50 miles (default, adjustable per user).
- Notifications: web-based in-app inbox (dashboard), stored in the database. Email/push can be added later.
- Language: Python (FastAPI + SQLAlchemy). SQLite for local dev, Postgres for production via `DATABASE_URL`.
- Lookahead: 180 days.
- Multi-user from day one: users log in with Spotify OAuth; events are shared across users, notifications/profiles are per user. Refresh tokens are encrypted at rest.
- Caveat: Spotify apps in development mode are limited to a small allowlist of users (about 25, added manually in the developer dashboard). Opening to the public requires Spotify's extended-quota approval.

## Scaffold status
Phase 1 skeleton is in `src/concerts/` (config, db schema, security, Spotify OAuth, FastAPI app). Not yet run: Python must be installed and API keys supplied.

## Phase 0: Setup (needs the user)
- Create a Spotify developer app with scopes `user-top-read`, `user-follow-read`, `user-read-recently-played`, `playlist-modify-private`. Localhost redirect URI.
- Get a Ticketmaster Discovery API key. Optionally SeatGeek or Bandsintown later.
- Get a Last.fm API key for similar-artist data.
- Store secrets in `.env` (gitignored). Nothing hardcoded.

**Exit check:** a script prints my top 10 artists from Spotify.

## Phase 1: Foundation
- Layout: `src/{spotify,events,discovery,playlist,notify}.py`, `state.db` (SQLite), `config.yaml`, `main.py`.
- OAuth flow with refresh-token storage so unattended runs work.
- SQLite tables: `artists`, `events`, `notified`, `rejected`, `playlist_history`.

## Phase 2: Taste profiler
- Fetch top artists (short, medium, long term), followed artists, recent plays.
- Build profile: weighted artist list plus genre counts. Cache 7 days.

**Finding (live run, 2026-12-16):** Spotify returned no `genres` for any artist. Genre data must come from another source (MusicBrainz tags need no key; Last.fm tags are better but need a free key). Add an enrichment step before Phase 5. Phase 2 tolerates missing genres (`has_genres` flag).

## Phase 3: Events scout
- Query events API by location and radius, next 90 days, music only.
- Normalize artist names (lowercase, strip "feat.", punctuation).
- Store events, dedupe by event ID.

## Phase 4: Alerts (first useful milestone)
- Match event artists against the profile (exact + fuzzy).
- Skip anything already in `notified`.
- Send digest, record what was sent.

**Exit check:** a real alert about a real upcoming show.

## Phase 5: Discovery agent (the LLM stage)
- Input: profile plus nearby artists I don't listen to.
- Enrich candidates with Last.fm similar-artist links and tags. Spotify's Related Artists and Recommendations endpoints are deprecated; do not use them.
- Prompt the LLM to score each candidate 0-10 for fit with a one-line reason, structured JSON output. Use a current Claude model; check the API docs first.
- Keep top N, exclude anything in `rejected`.

## Phase 6: Playlist builder
- Resolve each chosen artist via Spotify search, fetch top tracks (verify endpoint still available to this app).
- Create or update one private playlist ("Local Shows: <month>"), 2-3 tracks per artist.
- Log in `playlist_history`.

## Phase 7: Orchestration and feedback
- `main.py` runs stages in order; one failing stage must not kill the rest.
- Schedule weekly (Claude Code scheduled task, Task Scheduler, or GitHub Actions).
- Digest includes playlist link and show dates. Provide a simple way to mark suggestions "not for me" -> `rejected`.

## Rules for the agent
- Build in phase order; stop at each exit check and confirm with the user.
- Keep stages as plain functions. Only the discovery stage calls an LLM.
- Never commit secrets. No playlist creation or notifications in testing without a `--dry-run` flag.
- Handle rate limits and empty results gracefully.
- Report any deprecated or restricted endpoint before working around it.
