# ConcertFinder

A multi-user web app that connects to your Spotify, finds concerts near Seattle, and tells you:

1. **Playing near you**: shows by artists you already listen to.
2. **You might like**: nearby artists you don't listen to yet, picked and explained by an LLM ranking step, with "sounds like" artists from your own listening.
3. **A playlist per artist**: press **+ Playlist** on any show to put that artist's songs in one private Spotify playlist, to hear them before you buy a ticket.

It is also a worked example of building an LLM step the way you would for production: one narrow LLM stage, structured output, code that validates everything the model says, a deterministic fallback, golden evals, and CI.

## How it works

```mermaid
flowchart LR
    subgraph Weekly job
      S[Sync events<br/>JamBase] --> G[Genre tiers]
      P[Spotify profile<br/>top + followed artists] --> G
      G --> A[Alerts<br/>pure code]
      G --> C[Candidate shortlist<br/>pure code]
      C --> R[LLM ranking<br/>headless claude -p, no tools]
      R --> V{Validate}
      V -- ok --> DB[(SQLite / Postgres)]
      V -- bad or failed --> F[Deterministic fallback] --> DB
      A --> DB
    end
    DB --> W[FastAPI dashboard]
    W -- + Playlist --> PL[Spotify playlist]
```

| Stage | What it does | Module |
|---|---|---|
| Sync | Pulls Seattle-area concerts (50 mi, 180 days) from JamBase behind an `EventProvider` interface | `events/` |
| Profile | Weights your top and followed artists into a taste profile | `profile.py` |
| Genres | Spotify no longer returns artist genres to new apps, so genres come from tiers: JamBase tags, Wikidata, MusicBrainz, iTunes Search, then a validated LLM guess for tiny acts. Every row records its source | `genres.py`, `wikidata.py`, `itunes.py`, `genre_guess.py` |
| Taste | Collapses fine genres ("cloud rap", "trap") into broad buckets so the profile reflects your whole listening, not just the biggest slice | `taxonomy.py` |
| Alerts | Matches your artists to upcoming shows | `alerts.py` |
| Discovery | Code builds a diverse shortlist, the LLM ranks it and writes one-line reasons, code validates the result | `discovery.py`, `ranker.py`, `discover.py` |
| Playlist | One private playlist per user, holding the artist you chose last (up to 10 songs) | `playlist.py` |
| Web | Server-rendered dashboard, CSRF-protected forms, no JavaScript | `main.py`, `views.py` |

## Engineering choices worth a look

**The LLM is one narrow, boxed-in step.**
- It runs as headless `claude -p` on a Claude subscription (no API key to leak), with **no tools at all** (`--tools ""`), no MCP servers, no saved sessions, from an empty temp directory, with a hard timeout.
- The output shape is enforced with `--json-schema`, and prompts are versioned files (`prompts/discovery_v3.md`, `prompts/genre_guess_v1.md`) whose hash is stored with every run.

**Prompt injection is treated as a data problem.**
- Artist, venue and event names are untrusted. They go into the prompt as escaped JSON inside delimited data blocks (`<`, `>` and `&` can never forge a closing tag), and the system prompt says the blocks are data.
- Because the model has no tools, the worst a hostile name can do is bend the JSON it returns, and plain code validates that JSON.

**Code validates every model answer.**
- Picks must reference real candidate `event_id`s, reasons are length-capped and cleaned, `similar_to` names must be copied exactly from your own artists, and genre guesses must be names we asked about, at high or medium confidence, in genres the taxonomy can place.
- A bad answer costs one pick or label, never correctness.

**Graceful failure.** If the LLM call fails or returns junk, a deterministic ranking is used and the run is marked `fallback`. A throttled backup data source is a warning, not a failed stage.

**Cost guards.**
- Discovery is skipped when the input hash is unchanged since the last LLM run (`--force` overrides), so a quiet week costs nothing.
- Genre lookups have per-run budgets, paced requests, retry windows for misses, and stop early when a service throttles.
- LLM calls have attempt and timeout limits, and token usage is recorded per run.

**Evals.** 13 golden cases (clear genre matches, mixed taste, explore quota, `max_picks`, "nothing relevant means low confidence", "unknown artists are not invented", and three injection cases in an artist name, a venue field and forged tags). `python -m concerts.evals` runs offline: it checks the code-only shortlist against each case and that injection text cannot break out of the data block. `python -m concerts.evals --live` also sends each case to the real model and grades its picks: no invented shows, within `max_picks` and the explore quota, only suitable events, no forbidden text, hedged wording for artists it cannot verify, and low confidence when nothing fits.

**Honest about platform limits.** Spotify's development mode blocks artist top-tracks and genres and cannot delete playlists, so the app searches for exact-credit songs and keeps exactly one playlist per user, replacing a playlist only when Spotify says the old one is gone.

**Security basics.**
- Spotify refresh tokens are stored Fernet-encrypted, OAuth uses a `state` check, and the session cookie is signed.
- Every query on user data is scoped to the signed-in user, forms carry a per-session CSRF token, and all rendered data is HTML-escaped.
- The repo is public, so a secret-blocking hook plus a gitleaks CI job guard against committing keys.

## Quality gates

- **CI** (`.github/workflows/ci.yml`): `ruff check`, `ruff format --check`, `pytest` (350+ tests that never call real APIs), and a gitleaks secret scan.
- **AI PR review** (`.github/workflows/claude-review.yml`): every PR is reviewed against the rubric in `CLAUDE.md` (secrets, per-user isolation, deprecated endpoints, OAuth safety, duplicate notifications, side effects in tests).
- **Claude Code tooling** (`.claude/`): a pre-tool hook that blocks secret leaks, scoped permissions (deny-reading `.env`, no force pushes), and a `/pre-pr` checklist command.
- One branch and one PR per change; the owner merges.

## Run it

Requires Python 3.12, a Spotify developer app, and a JamBase API key (free trial). The ranking step also needs the `claude` CLI logged in; without it, discovery falls back to the deterministic ranking.

```powershell
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
copy .env.example .env      # then fill in the keys (never commit .env)
$env:PYTHONPATH = "src"
.\.venv\Scripts\python.exe -m uvicorn concerts.main:app --port 8000
```

Open http://127.0.0.1:8000 and log in with Spotify. Then:

```powershell
python -m concerts.weekly              # profile, sync, genres, alerts, discovery
python -m concerts.weekly --dry-run    # report only, no writes
python -m concerts.evals [--live]
python -m pytest -q
```

`scripts\install_weekly_task.ps1` registers the weekly job in Windows Task Scheduler.

## Status and roadmap

See `STATUS.md` for the running log and `PLAN.md` for the phases. Next: use 👍/👎 feedback in ranking, a Last.fm genre tier, and Alembic migrations before any hosted database.

Concert data by [JamBase](https://www.jambase.com).
