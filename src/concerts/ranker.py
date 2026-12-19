"""Discovery, stage 2: the LLM ranks and explains the code-built shortlist.

The model never decides what exists or what gets stored. Code builds the candidate list, the model
only orders and explains it, and code validates the answer:
  * output must match the schema (Pydantic);
  * every `event_id` must be one we offered, so the model cannot invent or smuggle in shows;
  * duplicates, over-long reasons and the explore quota are enforced here, not trusted;
  * if the model fails, times out or returns nothing valid, we fall back to the deterministic
    ranking with a templated reason. The feature degrades; it never breaks.

Prompt-injection posture: artist/venue text is untrusted and appears ONLY inside a JSON data block,
JSON-escaped (including < > &) so it cannot forge a closing tag. The model has no tools. The worst a
hostile event name can do is bend a ranking, and the reasons are escaped again at render time.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

from .discovery import Candidate
from .llm import LlmClient, LlmError
from .profile import normalize_name
from .taxonomy import artists_outside_top_taste, buckets_for, label_for, taste_summary

PROMPT_VERSION = (
    "discovery_v3"  # v2: broad taste split; v3: each pick names similar artists the listener plays
)
TASTE_SHOWN = 8
OTHER_ARTISTS_SHOWN = 8
PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts"
MAX_REASON_CHARS = 160
MAX_EXPLORE_PICKS = 2
MAX_SIMILAR = 3
TOP_ARTISTS_SHOWN = 15
TOP_GENRES_SHOWN = 10

SCHEMA: dict = {
    "type": "object",
    "properties": {
        "picks": {
            "type": "array",
            "maxItems": 15,
            "items": {
                "type": "object",
                "properties": {
                    "event_id": {"type": "integer"},
                    "score": {"type": "number", "minimum": 0, "maximum": 1},
                    "reason": {"type": "string", "maxLength": 200},
                    "similar_to": {
                        "type": "array",
                        "maxItems": 3,
                        "items": {"type": "string", "maxLength": 60},
                    },
                },
                "required": ["event_id", "score", "reason", "similar_to"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["picks"],
    "additionalProperties": False,
}


class RankError(Exception):
    """The model answered, but not with anything we can use. Messages never include content."""


class _Pick(BaseModel):
    event_id: int
    score: float = Field(ge=0, le=1)
    reason: str = Field(min_length=1, max_length=200)
    similar_to: list[str] = Field(
        default_factory=list
    )  # no cap here: clean_similar trims to 3, so one long list never discards the whole reply


class _Picks(BaseModel):
    picks: list[_Pick] = Field(max_length=15)


@dataclass
class RankedPick:
    event_id: int
    score: float  # 0-1
    reason: str
    similar: list[str] = field(default_factory=list)  # artists the listener plays that this one resembles


@dataclass
class RankResult:
    picks: list[RankedPick]
    source: str  # 'llm' | 'fallback'
    prompt_version: str
    prompt_hash: str
    input_hash: str
    candidates: int
    model: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    duration_ms: int = 0
    note: str | None = None


def load_prompt(version: str = PROMPT_VERSION) -> tuple[str, str]:
    """(prompt text, short content hash). The hash is stored with every run for provenance."""
    text = (PROMPTS_DIR / f"{version}.md").read_text(encoding="utf-8")
    return text, hashlib.sha256(text.encode()).hexdigest()[:16]


_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def clean_text(value: object, limit: int) -> str:
    """Single-line, control-character-free, length-capped text."""
    s = _CONTROL.sub(" ", str(value or ""))
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "…"


def data_json(obj: object) -> str:
    """Compact JSON that cannot contain a literal <, > or & (so no forged closing tags)."""
    text = json.dumps(obj, ensure_ascii=True, separators=(",", ":"))
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def listener_block(profile: dict, max_picks: int) -> dict:
    artists = sorted(profile.get("artists", {}).values(), key=lambda a: -a["weight"])
    summary = taste_summary(profile)
    return {
        "max_picks": max_picks,
        "top_artists": [clean_text(a["name"], 60) for a in artists[:TOP_ARTISTS_SHOWN]],
        # The broad split and the artists outside the biggest slice, so the model sees the whole
        # person. The fine genres alone (ten flavours of rap) made a mixed listener look one-note.
        "taste": [{"genre": label_for(b), "percent": pct} for b, pct in summary.shares[:TASTE_SHOWN]],
        "unclassified_percent": summary.uncategorized_pct,
        "also_listens_to": [
            clean_text(n, 60) for n in artists_outside_top_taste(profile, OTHER_ARTISTS_SHOWN)
        ],
        "top_genres": [clean_text(g, 40) for g in list(profile.get("genres", {}))[:TOP_GENRES_SHOWN]],
    }


def shown_artists(profile: dict) -> dict[str, str]:
    """{normalized name: display name} for exactly the listener artists the model is shown. A
    `similar_to` entry is only accepted if it is one of these, so the model cannot invent artists."""
    block = listener_block(profile, 0)
    return {
        normalize_name(n): n for n in block["top_artists"] + block["also_listens_to"] if normalize_name(n)
    }


def clean_similar(names: list[str], allowed: dict[str, str] | None) -> list[str]:
    """Keep only artists from the listener's shown list (canonical spelling), unique, at most 3."""
    out: list[str] = []
    for name in names:
        shown = (allowed or {}).get(normalize_name(clean_text(name, 60)))
        if shown and shown not in out:
            out.append(shown)
    return out[:MAX_SIMILAR]


def similar_by_genre(profile: dict, cand: Candidate, n: int = 2) -> list[str]:
    """Code-only fallback: the listener's most-played artists that share the candidate's broad genres."""
    wanted = set(cand.matched_buckets) or set(cand.genres)
    artists = sorted(profile.get("artists", {}).values(), key=lambda a: -a["weight"])
    out: list[str] = []
    for a in artists:
        buckets = {b for g in a.get("genres", []) for b in buckets_for(g)}
        if buckets & wanted and normalize_name(a["name"]) != normalize_name(cand.artist):
            out.append(clean_text(a["name"], 60))
        if len(out) == n:
            break
    return out


def candidate_block(c: Candidate) -> dict:
    return {
        "event_id": c.event_id,
        "artist": clean_text(c.artist, 80),
        "also_on_bill": [clean_text(p, 60) for p in c.performers if p != c.artist][:3],
        "genres": [clean_text(g, 30) for g in c.genres],
        "venue": clean_text(c.venue, 60),
        "city": clean_text(c.city, 40),
        "date": c.starts_at.date().isoformat(),
        "fit_hint": c.score,
        "explore": c.explore,
    }


def build_user_message(profile: dict, candidates: list[Candidate], max_picks: int) -> str:
    return (
        "<listener>\n"
        + data_json(listener_block(profile, max_picks))
        + "\n</listener>\n<candidates>\n"
        + data_json([candidate_block(c) for c in candidates])
        + "\n</candidates>"
    )


def fingerprint(prompt_hash: str, message: str) -> str:
    """Identifies an exact (prompt, input) pair: same fingerprint means the answer would not change."""
    return hashlib.sha256((prompt_hash + message).encode()).hexdigest()[:16]


def validate_picks(
    data: dict, candidates: list[Candidate], limit: int, allowed: dict[str, str] | None = None
) -> list[RankedPick]:
    """Keep only picks that are well-formed, offered, unique and within the explore quota."""
    try:
        parsed = _Picks.model_validate(data)
    except ValidationError:
        raise RankError("model output did not match the schema") from None
    by_id = {c.event_id: c for c in candidates}
    seen: set[int] = set()
    explore_used = 0
    out: list[RankedPick] = []
    for p in sorted(parsed.picks, key=lambda p: -p.score):
        cand = by_id.get(p.event_id)
        reason = clean_text(p.reason, MAX_REASON_CHARS)
        if cand is None or p.event_id in seen or not reason:
            continue  # unknown (invented) id, duplicate, or nothing left after cleaning
        if cand.explore:
            if explore_used >= MAX_EXPLORE_PICKS:
                continue
            explore_used += 1
        seen.add(p.event_id)
        out.append(RankedPick(p.event_id, round(p.score, 3), reason, clean_similar(p.similar_to, allowed)))
        if len(out) == limit:
            break
    if not out:
        raise RankError("model output contained no usable picks")
    return out


def _pretty(bucket: str) -> str:
    return bucket.replace("-and-", " & ").replace("-", " ")


def fallback_picks(candidates: list[Candidate], limit: int, profile: dict | None = None) -> list[RankedPick]:
    """Deterministic ranking with a templated reason, used when the LLM is unavailable."""
    scored = [c for c in candidates if not c.explore and c.score > 0]
    scored.sort(key=lambda c: (-c.score, c.starts_at, c.event_id))
    return [
        RankedPick(
            c.event_id,
            c.score,
            "Matches your " + ", ".join(_pretty(b) for b in c.matched_buckets[:2]) + " listening.",
            similar_by_genre(profile, c) if profile else [],
        )
        for c in scored[:limit]
    ]


def rank(
    client: LlmClient | None,
    profile: dict,
    candidates: list[Candidate],
    *,
    max_picks: int = 10,
    timeout: float = 180.0,
    attempts: int = 2,
) -> RankResult:
    system, prompt_hash = load_prompt()
    message = build_user_message(profile, candidates, max_picks)
    base = RankResult(
        picks=[],
        source="fallback",
        prompt_version=PROMPT_VERSION,
        prompt_hash=prompt_hash,
        input_hash=fingerprint(prompt_hash, message),
        candidates=len(candidates),
    )
    if not candidates:
        base.note = "no candidates"
        return base
    if client is None:
        base.picks, base.note = fallback_picks(candidates, max_picks, profile), "LLM disabled"
        return base

    problems: list[str] = []
    for _ in range(attempts):
        try:
            result = client.complete_json(system, message, SCHEMA, timeout=timeout)
            base.picks = validate_picks(result.data, candidates, max_picks, shown_artists(profile))
        except (LlmError, RankError) as e:
            problems.append(str(e))
            continue
        base.source, base.model = "llm", result.model
        base.input_tokens, base.output_tokens = result.input_tokens, result.output_tokens
        base.duration_ms = result.duration_ms
        base.note = "; ".join(problems) or None
        return base
    base.picks = fallback_picks(candidates, max_picks, profile)
    base.note = "LLM failed, used fallback: " + "; ".join(problems)
    return base
