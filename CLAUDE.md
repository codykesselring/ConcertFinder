# ConcertFinder

Multi-user web app: connects to a user's Spotify, finds concerts near them (JamBase, behind an `EventProvider` interface), alerts them when artists they listen to are playing, suggests nearby artists they don't listen to, and builds a personalized playlist. See `PLAN.md` for phases.

## Stack
Python 3.12, FastAPI, SQLAlchemy 2 (SQLite in dev, Postgres in prod via `DATABASE_URL`), httpx. Source in `src/concerts/`. Run with `PYTHONPATH=src python -m uvicorn concerts.main:app`.

## Review rubric (used by PR review and /code-review)
Flag as **blocking** any change that:
1. **Commits or logs secrets**: API keys, client secrets, session/encryption keys, OAuth codes, access or refresh tokens. Refresh tokens must be stored only encrypted (`security.encrypt`). `.env` and any `*secret*` file must stay gitignored.
2. **Breaks per-user isolation**: every query on user data (notifications, profile, playlists) must be scoped to the current user's id. Events are shared; everything else is not.
3. **Uses deprecated Spotify endpoints**: Related Artists, Recommendations, Audio Features/Analysis, 30s previews. Similar-artist and genre data comes from Last.fm/MusicBrainz or the LLM, since Spotify no longer returns genres.
4. **Skips OAuth safety**: the `state` check in the callback must remain; no tokens in URLs or templates.
5. **Duplicates notifications**: `notifications` has a unique constraint on (user, event, kind); inserts must respect it.
6. **Has side effects in tests or dry runs**: creating playlists or sending notifications must honor `--dry-run` and never run in tests against real APIs.

Flag as **should fix**: LLM calls outside the discovery stage; new stages without tests; unhandled API errors or rate limits (one failing stage must not stop the pipeline); unescaped user or API data rendered into HTML; missing type hints on new public functions.

Do not nitpick style that a formatter would handle. Prefer a few high-confidence findings over many speculative ones.

## Conventions
- Stages are plain functions; only the discovery stage calls an LLM.
- Config comes from `config.settings`; never read `os.environ` ad hoc.
- Keep secrets out of commit messages, PR descriptions and screenshots.
