"""Wikidata genre lookups: free, no API key, and many artists per request.

One SPARQL query takes up to `batch_size` artist names and returns every genre (property P136) of
every person or musical group whose English label or alias equals the name. Aliases matter: Kanye
West's item is labelled "Ye" with "Kanye West" as an alias.

Safety rules, same spirit as the MusicBrainz client:
  * exact label/alias match only (SPARQL VALUES), humans and musical groups only;
  * if a name matches two different items (e.g. two bands called "Phoenix") the result is
    'ambiguous' and no genres are used. No genres beats wrong genres;
  * a failing endpoint raises WikidataError so the batch stops instead of hammering it.

Wikidata's data is CC0, so there are no licence strings attached.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable

import httpx

from .genres import Lookup, ProviderError, canon_genre, retry_after_seconds

ENDPOINT = "https://query.wikidata.org/sparql"
MAX_GENRES = 8
MAX_WAIT = 30.0

QUERY = """
SELECT ?name ?item ?sl ?genreLabel WHERE {{
  VALUES ?name {{ {values} }}
  {{ ?item rdfs:label ?name }} UNION {{ ?item skos:altLabel ?name }}
  {{ ?item wdt:P31 wd:Q5 . ?item wdt:P106/wdt:P279* wd:Q639669 }}
  UNION {{ ?item wdt:P31 ?t . VALUES ?t {{ {group_types} }} }}
  ?item wikibase:sitelinks ?sl .
  OPTIONAL {{ ?item wdt:P136 ?genre . }}  # optional: namesakes without genres must still count as candidates
  SERVICE wikibase:label {{ bd:serviceParam wikibase:language "en". }}
}}
"""
# Musical group, rock band, ensemble, duo, musical project, hip hop group.
GROUP_TYPES = "wd:Q215380 wd:Q5741069 wd:Q2088357 wd:Q56816954 wd:Q105756498 wd:Q9212979"

# Several items share a name: take the famous one only if it clearly dwarfs the rest.
DOMINANT_MIN_SITELINKS = 30
DOMINANCE_RATIO = 10


class WikidataError(ProviderError):
    pass


def _literal(name: str) -> str:
    """A quoted SPARQL string for `name` (the caller adds the language tag). Quotes, backslashes and
    control characters are neutralised so a name can never break out of the literal."""
    clean = re.sub(r"[\x00-\x1f\\\"]", " ", name).strip()
    return f'"{clean}"'


def _dominant(found: dict[str, list[str]], sitelinks: dict[str, int]) -> dict[str, list[str]]:
    """Keep only the clearly most notable item, or return everything (still ambiguous)."""
    ranked = sorted(found, key=lambda i: -sitelinks.get(i, 0))
    top, second = sitelinks.get(ranked[0], 0), sitelinks.get(ranked[1], 0)
    if top >= DOMINANT_MIN_SITELINKS and top >= DOMINANCE_RATIO * max(second, 1):
        return {ranked[0]: found[ranked[0]]}
    return found


def parse_bindings(names: list[str], bindings: list[dict]) -> dict[str, Lookup]:
    """Turn SPARQL result rows into {name: Lookup}. Pure; easy to test."""
    items: dict[str, dict[str, list[str]]] = {}  # name -> item uri -> genres
    sitelinks: dict[str, int] = {}  # item uri -> number of Wikipedia/Wikimedia pages (a notability proxy)
    for row in bindings:
        try:
            name, item = row["name"]["value"], row["item"]["value"]
        except KeyError:
            continue
        genres = items.setdefault(name, {}).setdefault(item, [])  # every candidate counts, genres or not
        genre = row.get("genreLabel", {}).get("value", "")
        if genre and not re.fullmatch(r"Q\d+", genre):  # a bare Q-id means no English label
            g = canon_genre(genre)
            if g and g not in genres:
                genres.append(g)
        try:
            sitelinks[item] = int(row.get("sl", {}).get("value", 0))
        except ValueError:
            pass
    out: dict[str, Lookup] = {}
    for name in names:
        found = items.get(name, {})
        if len(found) > 1:
            found = _dominant(found, sitelinks)
        if not found:
            out[name] = Lookup("no_match", [])
        elif len(found) > 1:
            out[name] = Lookup("ambiguous", [])
        else:
            (item, genres), *_ = found.items()
            out[name] = (
                Lookup("matched", genres[:MAX_GENRES], item.rsplit("/", 1)[-1])
                if genres
                else Lookup("no_match", [])
            )
    return out


class WikidataClient:
    source = "wikidata"

    def __init__(
        self,
        user_agent: str,
        *,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        batch_size: int = 40,
        max_attempts: int = 3,
    ):
        self._client = client or httpx.Client(timeout=75.0)
        self._headers = {"User-Agent": user_agent, "Accept": "application/sparql-results+json"}
        self._sleep = sleep
        self._max_attempts = max_attempts
        self.batch_size = batch_size

    def find_many(self, names: list[str]) -> dict[str, Lookup]:
        names = list(dict.fromkeys(n for n in names if n.strip()))
        if not names:
            return {}
        # Labels are stored under "en" or the newer language-neutral "mul"; match either.
        values = " ".join(f"{_literal(n)}@en {_literal(n)}@mul" for n in names)
        query = QUERY.format(values=values, group_types=GROUP_TYPES)
        # _literal rewrote some characters, so remember which literal each original name maps to.
        by_literal = {re.sub(r"[\x00-\x1f\\\"]", " ", n).strip(): n for n in names}
        for attempt in range(1, self._max_attempts + 1):
            try:
                resp = self._client.post(ENDPOINT, data={"query": query}, headers=self._headers)
            except httpx.HTTPError as e:
                if attempt == self._max_attempts:
                    raise WikidataError(f"Wikidata request failed: {type(e).__name__}") from None
                self._sleep(3.0 * attempt)
                continue
            if resp.status_code in (429, 502, 503, 504):
                if attempt == self._max_attempts:
                    raise WikidataError(f"Wikidata is throttling or down (HTTP {resp.status_code})")
                retry = retry_after_seconds(resp.headers.get("Retry-After"))
                self._sleep(min(max(retry, 1.0) * attempt, MAX_WAIT))
                continue
            if resp.status_code != 200:
                raise WikidataError(f"Wikidata returned HTTP {resp.status_code}")
            try:
                bindings = resp.json()["results"]["bindings"]
            except (ValueError, KeyError):
                raise WikidataError("Wikidata returned an unexpected response") from None
            cleaned = [dict(b) for b in bindings]
            for b in cleaned:  # map the literal we sent back to the caller's original name
                if "name" in b and b["name"].get("value") in by_literal:
                    b["name"] = {"value": by_literal[b["name"]["value"]]}
            return parse_bindings(names, cleaned)
        raise WikidataError("Wikidata lookup failed")  # unreachable; keeps type checkers happy
