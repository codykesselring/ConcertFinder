# Status log (last updated 2026-12-17)

Resume point: **JamBase is the chosen event source; the provider, parser and storage are built and tested against mocked data, but have never run against the live API.** Next step needs the user to start the JamBase trial and put `JAMBASE_API_KEY` in `.env`. SeatGeek approval is still pending as an optional second source.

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

## Next (in order)
1. User starts the JamBase trial (data.jambase.com) and puts `JAMBASE_API_KEY` in `.env` (never in chat). Then: live test call for Seattle (47.6062,-122.3321, 50 mi, 180 days), verify field names and `eventType`, check `totalItems`, then add a sync entry point and schedule it.
2. Optional: SeatGeek key when approved, as a second provider behind the same interface.
3. Alerts (Phase 4): match followed/top artists to events, dedupe via the `notifications` unique constraint, show in the dashboard inbox.
4. Genre enrichment (MusicBrainz or Last.fm), then the discovery agent (Phase 5, the only LLM stage), then the playlist builder (Phase 6), then scheduling (Phase 7).

## Open items / housekeeping
- **Rotate the Spotify client secret** (it was pasted into chat) and put the new value only in `.env`.
- **Delete `client_id_secret.txt`** from the project folder (plaintext credentials; gitignored but still on disk).
- Repo is **public**. Never commit `.env`, tokens or keys. Scan staged files before every push.
- Unused repo secret `ANTHROPIC_API_KEY` can be deleted: `gh secret delete ANTHROPIC_API_KEY --repo codykesselring/ConcertFinder`.
- Minor review follow-ups not yet done: strip the BOM from `tests/test_profile.py`; widen the stale-profile fallback to also catch `KeyError`/`ValueError` (with a test); consider making `?refresh=1` a POST.
- If the reviewer token ever returns `401 Invalid bearer token`: re-run `claude setup-token`, paste the browser code into the terminal, and store the **final printed token** (not the browser code) with `gh secret set CLAUDE_CODE_OAUTH_TOKEN`.
- Local dev server may still be running on 127.0.0.1:8000 (a python pair, started 2026-12-16 5:51 PM, pre-dating the profiler merge). Restart it to pick up the new dashboard.

## How to run
- Python 3.12 venv in `.venv`; `pip install -r requirements.txt`; copy `.env.example` to `.env` and fill in.
- Server: `$env:PYTHONPATH="src"; .\.venv\Scripts\python.exe -m uvicorn concerts.main:app --port 8000`
- Tests: `.\.venv\Scripts\python.exe -m pytest -q`
- Pushing from the agent shell needs `$env:GIT_TERMINAL_PROMPT="1"; $env:GCM_INTERACTIVE="true"`. `gh` lives at `C:\Program Files\GitHub CLI`, git at `C:\Program Files\Git\cmd` (add both to PATH in new shells).
- Workflow: one branch + PR per change; scan staged files for secrets first; the owner merges.
