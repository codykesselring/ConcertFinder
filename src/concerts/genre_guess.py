"""Last-resort genre labels from a language model, for artists no database knows.

Wikidata and MusicBrainz cover notable artists. What is left is small acts. Headless Claude (no
tools, so a hostile artist name can do nothing but bend the JSON it returns) labels the ones it
actually recognises and says "unknown" for the rest. Everything it says is validated by code:
names must be ones we asked about, genres must be ones the taxonomy can place in a broad bucket,
and only "high"/"medium" confidence is stored. Rows are stored with source "llm" so they are
distinguishable from database facts.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import ArtistGenre
from .genres import MAX_GENRES, RETRY_MISSES_AFTER, canon_genre
from .llm import LlmClient, LlmError
from .ranker import PROMPTS_DIR, clean_text, data_json
from .taxonomy import buckets_for

log = logging.getLogger(__name__)

PROMPT_VERSION = "genre_guess_v1"
SOURCE = "llm"
MAX_PER_RUN = 40
TRUSTED = {"high", "medium"}

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["artists"],
    "properties": {
        "artists": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["name", "genres", "confidence"],
                "properties": {
                    "name": {"type": "string"},
                    "genres": {"type": "array", "items": {"type": "string"}},
                    "confidence": {"type": "string", "enum": ["high", "medium", "unknown"]},
                },
            },
        }
    },
}


@dataclass
class GuessResult:
    asked: int = 0
    labelled: int = 0
    unknown: int = 0
    error: str | None = None


def build_message(names: list[str]) -> str:
    return f"<artists>\n{data_json([clean_text(n, 80) for n in names])}\n</artists>"


def validate(data: dict, asked: dict[str, str]) -> dict[str, list[str]]:
    """{norm: genres} for artists the model labelled with confidence. `asked` is {exact name: norm}.

    Anything not asked about, repeated, low confidence, or with genres the taxonomy cannot place is
    dropped, so a bad answer costs a label, never correctness."""
    out: dict[str, list[str]] = {}
    for item in data.get("artists") or []:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        norm = asked.get(clean_text(name, 80)) if isinstance(name, str) else None
        if norm is None or norm in out or item.get("confidence") not in TRUSTED:
            continue
        genres: list[str] = []
        for g in item.get("genres") or []:
            if not isinstance(g, str):
                continue
            g = canon_genre(clean_text(g, 40))
            if g and g not in genres and buckets_for(g):
                genres.append(g)
        if genres:
            out[norm] = genres[:MAX_GENRES]
    return out


def guess_genres(
    session: Session,
    artists: list[tuple[str, str]],
    client: LlmClient | None,
    *,
    limit: int = MAX_PER_RUN,
    now: datetime | None = None,
    timeout: float = 180.0,
) -> GuessResult:
    """Label `artists` ([(name, norm)], strongest first). Artists we already asked about recently
    and got no label for are skipped, so each week tries fresh names. `client=None` is a dry run."""
    now = now or datetime.now().replace(tzinfo=None)
    rows = {
        r.norm: r
        for r in session.scalars(select(ArtistGenre).where(ArtistGenre.norm.in_([k for _, k in artists])))
    }
    todo: list[tuple[str, str]] = []
    for name, norm in artists:
        row = rows.get(norm)
        recent_guess = row and row.source == SOURCE and now - row.fetched_at < RETRY_MISSES_AFTER
        if (row and row.status == "matched") or recent_guess:
            continue
        todo.append((name, norm))
    todo = todo[:limit]
    res = GuessResult(asked=len(todo))
    if client is None or not todo:
        return res

    asked = {clean_text(n, 80): k for n, k in todo}
    system = (PROMPTS_DIR / f"{PROMPT_VERSION}.md").read_text(encoding="utf-8")
    try:
        result = client.complete_json(system, build_message([n for n, _ in todo]), SCHEMA, timeout=timeout)
    except LlmError as e:
        res.error = str(e)
        return res
    found = validate(result.data, asked)
    for name, norm in todo:
        genres = found.get(norm, [])
        row = rows.get(norm) or ArtistGenre(norm=norm)
        row.name, row.genres, row.source, row.fetched_at = name, genres, SOURCE, now
        row.status, row.mbid = ("matched" if genres else "no_match"), None
        session.merge(row)
    session.commit()
    res.labelled = len(found)
    res.unknown = res.asked - res.labelled
    return res
