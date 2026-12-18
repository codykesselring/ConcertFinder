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


def bucket_weights(genre_weights: dict[str, float]) -> dict[str, float]:
    """Sum fine-genre weights into coarse buckets, normalised so the heaviest bucket is 1.0."""
    totals: dict[str, float] = {}
    for genre, weight in genre_weights.items():
        for b in buckets_for(genre):
            totals[b] = totals.get(b, 0.0) + weight
    top = max(totals.values(), default=0.0)
    return {b: round(w / top, 4) for b, w in totals.items()} if top else {}
