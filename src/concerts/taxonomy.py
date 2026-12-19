"""Map fine-grained genres onto JamBase's coarse event genres.

Event performers carry about 26 coarse JamBase slugs ('hip-hop-rap', 'edm', ...). A listener's
genres (from Wikidata, MusicBrainz) are fine-grained ('southern hip hop', 'cloud rap'). To compare
them we map every fine genre to the coarse buckets it belongs to. A genre may land in several
buckets ('pop rap' is both hip-hop-rap and pop).

Rules are ordered regexes over `canon_genre` output. Deliberately plain and testable. Unmatched
genres map to no bucket and simply don't contribute.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .genres import canon_genre

BUCKET_RULES: list[tuple[str, re.Pattern[str]]] = [
    (b, re.compile(p))
    for b, p in [
        (
            "hip-hop-rap",
            r"\b(hip hop|rap|trap|drill|boom bap|crunk|grime|rage|dirty south|gangsta|horrorcore)\b",
        ),
        ("rhythm-and-blues-soul", r"\b(r&b|rnb|rhythm and blues|soul|neo soul|motown)\b"),
        ("pop", r"\bpop\b|electropop|synthpop|synth pop|\bk ?pop\b"),
        ("kpop", r"\bk ?pop\b"),
        (
            "edm",
            r"\b(edm|electronic|electro|house|techno|trance|dubstep|drum and bass|dnb|bass|breakbeat"
            r"|future bass|hardstyle|rave|idm|ambient)\b|\bdance\b(?! (pop|rock|punk))|electro house",
        ),
        ("indie", r"\bindie\b|\balt(ernative)? rock\b|\bshoegaze\b|\bdream pop\b"),
        ("rock", r"\brock\b|\bgrunge\b"),
        ("punk", r"\bpunk\b|\bemo\b|post hardcore|hardcore punk"),
        ("metal", r"\bmetal\b|metalcore|deathcore|grindcore"),
        ("folk", r"\bfolk\b|singer songwriter"),
        ("country-music", r"\bcountry\b|honky tonk|outlaw"),
        ("americana", r"americana|\broots rock\b"),
        ("bluegrass", r"bluegrass"),
        ("jazz", r"\bjazz\b|bebop|\bswing\b"),
        ("blues", r"(?<!rhythm and )\bblues\b"),
        ("reggae", r"reggae|dancehall|\bska\b|\bdub\b"),
        ("latin", r"latin|reggaeton|salsa|bachata|cumbia"),
        ("classical", r"classical|orchestral|\bopera\b"),
        ("christian", r"gospel|christian|worship|\bccm\b"),
        ("funk", r"\bfunk\b"),
    ]
]


# JamBase's own genre slugs whose names would not survive the regexes (hyphenated or compound).
JAMBASE_SLUGS: dict[str, set[str]] = {
    "hip-hop-rap": {"hip-hop-rap"},
    "rhythm-and-blues-soul": {"rhythm-and-blues-soul"},
    "country-music": {"country-music"},
    "indie-rock": {"indie", "rock"},
    "blues-rock": {"blues", "rock"},
    "livetronica": {"edm"},
    "jamgrass": {"bluegrass"},
    "jamband": {"rock"},
    "kpop": {"kpop", "pop"},
}


def buckets_for(genre: str) -> set[str]:
    """Coarse JamBase buckets a (fine or coarse) genre belongs to. Slugs map to themselves."""
    g = canon_genre(genre)
    slug = g.replace(" ", "-")
    if slug in JAMBASE_SLUGS:  # an event genre that is already a JamBase slug: exact, no regex guessing
        return set(JAMBASE_SLUGS[slug])
    return {b for b, pat in BUCKET_RULES if pat.search(g)}


LABELS = {
    "hip-hop-rap": "Hip hop & rap",
    "rhythm-and-blues-soul": "R&B & soul",
    "pop": "Pop",
    "kpop": "K-pop",
    "edm": "Electronic",
    "indie": "Indie",
    "rock": "Rock",
    "punk": "Punk",
    "metal": "Metal",
    "folk": "Folk",
    "country-music": "Country",
    "americana": "Americana",
    "bluegrass": "Bluegrass",
    "jazz": "Jazz",
    "blues": "Blues",
    "reggae": "Reggae",
    "latin": "Latin",
    "classical": "Classical",
    "christian": "Gospel & Christian",
    "funk": "Funk",
}


def label_for(bucket: str) -> str:
    return LABELS.get(bucket, bucket.replace("-", " ").capitalize())


@dataclass
class TasteSummary:
    """The listener's taste at the level a person would describe it, not 40 micro-genres."""

    shares: list[tuple[str, float]]  # (bucket slug, percent of listening weight), biggest first
    uncategorized_pct: float  # listening weight whose artists have no genre information at all
    uncategorized: list[str]  # those artists, most-listened first


def _artist_buckets(artist: dict) -> set[str]:
    return {b for g in artist.get("genres", []) for b in buckets_for(g)}


def taste_summary(profile: dict) -> TasteSummary:
    """Split each artist's listening weight evenly across their broad buckets (a rap/pop artist counts
    half to each), and report separately how much weight has no genre data. Percentages add to 100."""
    artists = sorted(profile.get("artists", {}).values(), key=lambda a: -a["weight"])
    total = sum(a["weight"] for a in artists)
    if not total:
        return TasteSummary([], 0.0, [])
    shares: dict[str, float] = {}
    unknown = 0.0
    unknown_names: list[str] = []
    for a in artists:
        buckets = _artist_buckets(a)
        if not buckets:
            unknown += a["weight"]
            unknown_names.append(a["name"])
            continue
        for b in buckets:
            shares[b] = shares.get(b, 0.0) + a["weight"] / len(buckets)
    ordered = sorted(shares.items(), key=lambda kv: (-kv[1], kv[0]))
    return TasteSummary(
        [(b, round(100 * w / total, 1)) for b, w in ordered], round(100 * unknown / total, 1), unknown_names
    )


def artists_outside_top_taste(profile: dict, n: int = 8) -> list[str]:
    """Most-listened artists whose broad genres do NOT include the listener's biggest one. Shows the
    ranking model the rest of the person's taste, which the top-15 artists list would hide."""
    summary = taste_summary(profile)
    if not summary.shares:
        return []
    top = summary.shares[0][0]
    artists = sorted(profile.get("artists", {}).values(), key=lambda a: -a["weight"])
    out = [a["name"] for a in artists if (b := _artist_buckets(a)) and top not in b]
    return out[:n]


def bucket_weights(genre_weights: dict[str, float]) -> dict[str, float]:
    """Sum fine-genre weights into coarse buckets, normalised so the heaviest bucket is 1.0."""
    totals: dict[str, float] = {}
    for genre, weight in genre_weights.items():
        for b in buckets_for(genre):
            totals[b] = totals.get(b, 0.0) + weight
    top = max(totals.values(), default=0.0)
    return {b: round(w / top, 4) for b, w in totals.items()} if top else {}
