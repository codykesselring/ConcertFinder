# Status log (last updated 2026-12-19)

Resume point: **PRs #1-#27 are merged; the app is feature-complete for the original plan.** Pipeline: JamBase sync, Spotify profile, alerts, genre tiers (Wikidata, then MusicBrainz, then a headless-Claude guess stored with source `llm`; about 14% of listening is still unlabelled), discovery (code candidates with broad-taste scoring, headless `claude -p` ranking with `similar_to`, prompt `discovery_v3`, validation, fallback; evals `python -m concerts.evals [--live]`), and a weekly job (`python -m concerts.weekly`, Task Scheduler "ConcertFinder Weekly", Sunday 09:00). Dashboard: broad-genre taste bars, alerts, suggestions with reasons, similar artists and thumbs up/down. Playlist: every show has a `+ Playlist` button; ONE private playlist per user holds the most recently chosen artist (up to 10 songs, replaced when another artist is chosen; pressing the same artist again empties it) and the header links to it. Spotify dev mode blocks top-tracks and the app cannot delete playlists, so there is one playlist per user and a new one is made only on 403/404. Needs `JAMBASE_API_KEY` in `.env` for the sync stage.

Verified live: `eventType=concerts`, event/performer/venue/offer field names, paging (`totalPages`), `/v3/quota`. Unverified: whether performers carry an `x-isHeadliner` flag (the code falls back to API order).

## Done (all merged to `main` at github.com/codykesselring/ConcertFinder)
- PR #1 `CLAUDE.md`: project overview and PR review rubric.
- PR #2-#4 PR reviewer: GitHub Action (`.github/workflows/claude-review.yml`) that reviews every non-draft PR and posts a comment. Uses the owner's Claude subscription via the `CLAUDE_CODE_OAUTH_TOKEN` repo secret.
- PR #5 Taste profiler (`src/concerts/profile.py`): weighted artist/genre profile from Spotify top artists (3/2/1 by term) + followed artists, 7-day cache, 5-min refresh throttle, stale-cache fallback on HTTP errors. 15 tests pass.
- Phase 1 scaffold: FastAPI app, multi-user SQLAlchemy schema (SQLite dev / Postgres prod), Spotify OAuth login with encrypted refresh tokens, dashboard.
- Live check: Spotify login works; profile built for the owner's account (92 artists, 7 followed).

## Key finding
Spotify returned **no genres** for any artist. Genre matching needs another source: MusicBrainz tags (no key) or Last.fm tags (free key). Phase 2 tolerates this (`has_genres` flag). Must be solved before the discovery stage (Phase 5).

## JamBase integration (decided 2026-12-17; PR "jambase-events")
- Code: `src/concerts/events/{base,jambase,store}.py`. `EventProvider` interface so sources can be combined or swapped; `JamBaseProvider` (Bearer auth + User-Agent, paging at 100/page, retry/backoff on 429/5xx, no retry on quota errors, `max_pages` cap to protect the quota); `upsert_events` writes `events` + new `event_performers` table. 30 tests pass.
- **Unverified against a live response.** Field names (`identifier`, `startDate`, `performer[]`, `location.geo`, `offers[].category`) come from JamBase's OpenAPI spec via a summarizing agent. Also unconfirmed: `eventType` value (`concerts` vs `concert`, constant `EVENT_TYPE` in `jambase.py`). First live call should print one raw event and check these.
- Trial: 14 days, **1,000 calls total**, no credit card; then Developer plan (free, non-commercial, reported ~1,000 calls/month, $0.05/call overage; confirm on data.jambase.com/pricing). Rate limits: 3,600/hour, 120/min on trial. `GET /v3/quota` is free and reports usage.
- **Attribution required** on every plan once data is shown to end users: visible "Powered by JamBase" / "Concert data by JamBase" linked to https://www.jambase.com (rel="nofollow"), and ticket links exactly as returned (rel="nofollow"). Add this to the dashboard when events are displayed.
- Spend the trial wisely: don't start it until the code is ready for a live test. Use `perPage=100` and the `max_pages` cap. Querying 180 days within 50 mi may need many pages; check `totalItems` on the first call.
- Ruled out: Ticketmaster (needs company account), Bandsintown (artists only), PredictHQ (free tier radius too small), scraper actors (ToS risk). SerpApi Google Events (free 250 searches/month) is a possible gap-filler, unverified.

## Event data source history
- **Ticketmaster: ruled out.** Developer signup requires a company email and organization name; this is a personal project. Do not claim to be an organization.
- **SeatGeek: pending.** Owner applied for an account at platform.seatgeek.com and is waiting for approval. Expect a `client_id` (and secret). Put it in `.env` as `SEATGEEK_CLIENT_ID=` (add the variable to `config.py` and `.env.example`).
- **JamBase: backup.** 14-day free trial, then a reported free non-commercial tier (~1,000 calls/month; unverified, check data.jambase.com/pricing). Bearer-token auth plus a User-Agent header.
- **Bandsintown: not an option** (API limited to artists and their representatives).
- Design decision: the events scout takes a **provider interface** so SeatGeek and JamBase can be used together or swapped.

## Next (optional, in rough order)
1. Last.fm API key (user puts it in `.env`) as another genre tier for the tiny acts the model could not label.
2. Use the thumbs up/down feedback to improve ranking.
3. Alembic migrations before any hosted database; pin GitHub Actions to commit SHAs; accent folding in name matching; `GenreClient` Protocol.
4. The user should delete the "ConcertFinder test (delete me)" playlist in Spotify by hand (the app cannot).

## Open items / housekeeping
- Repo is **public**. Never commit `.env`, tokens or keys. Scan staged files before every push. Machine-specific and credential-handling notes live in the gitignored `STATUS.local.md`.
- Minor review follow-ups not yet done: strip the BOM from `tests/test_profile.py`; widen the stale-profile fallback to also catch `KeyError`/`ValueError` (with a test); consider making `?refresh=1` a POST.
- Attribution ("Concert data by JamBase", unmodified ticket links, `rel="nofollow"`) must ship with the first UI that shows events, and event/venue text and URLs must be HTML-escaped.

## How to run
- Python 3.12 venv in `.venv`; `pip install -r requirements.txt`; copy `.env.example` to `.env` and fill in.
- Server: `$env:PYTHONPATH="src"; .\.venv\Scripts\python.exe -m uvicorn concerts.main:app --port 8000`
- Tests: `.\.venv\Scripts\python.exe -m pytest -q`
- Workflow: one branch + PR per change; scan staged files for secrets first; the owner merges.
