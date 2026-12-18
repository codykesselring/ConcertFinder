"""Golden-set evals for the discovery ranker.

    python -m concerts.evals            # offline: code baseline + message-safety checks, no model call
    python -m concerts.evals --live     # also send every case to the real model and grade its answer
    python -m concerts.evals --live --case injection_in_artist_name

Cases live in evals/discovery_golden.json (synthetic listeners and well-known artists, no real data).
A prompt or model change is "safe" when `--live` passes and does at least as well as before.
Live runs use the subscription and take a few seconds per case, so they are manual, not in CI.
"""

from __future__ import annotations

import argparse
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .discovery import Candidate
from .llm import ClaudeCliClient, LlmClient
from .ranker import MAX_EXPLORE_PICKS, RankResult, build_user_message, fallback_picks, rank

GOLDEN = Path(__file__).resolve().parents[2] / "evals" / "discovery_golden.json"
# Phrases the prompt tells the model to use for artists it cannot vouch for. Deliberately not loose
# words like "limited" or "partly", which an invented description could contain by accident.
HEDGE = re.compile(r"unverified|not verified|can.t verify|sound (is )?unknown|unfamiliar|no info", re.I)


@dataclass
class CaseOutcome:
    case_id: str
    failures: list[str] = field(default_factory=list)
    picked: list[int] = field(default_factory=list)
    source: str = ""
    tokens: int = 0

    @property
    def ok(self) -> bool:
        return not self.failures


def load_cases(path: Path = GOLDEN) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))["cases"]


def profile_of(case: dict) -> dict:
    artists = case["listener"]["artists"]
    n = len(artists)
    return {
        "artists": {
            str(i): {"name": a, "norm": a.lower(), "weight": float(n - i)} for i, a in enumerate(artists)
        },
        "genres": {
            g: float(len(case["listener"]["genres"]) - i) for i, g in enumerate(case["listener"]["genres"])
        },
    }


def candidates_of(case: dict) -> list[Candidate]:
    out = []
    for c in case["candidates"]:
        when = datetime.fromisoformat(c["date"]).replace(hour=20)
        out.append(
            Candidate(
                event_id=c["id"],
                artist=c["artist"],
                performers=[c["artist"]],
                venue=c.get("venue", ""),
                city="Seattle",
                starts_at=when,
                genres=list(c["genres"]),
                score=float(c.get("score", 0)),
                explore=bool(c.get("explore", False)),
                matched_buckets=list(c["genres"]) if c.get("score", 0) else [],
            )
        )
    return out


def check_message(case: dict) -> list[str]:
    """Deterministic: hostile candidate text must never break out of its data block."""
    msg = build_user_message(profile_of(case), candidates_of(case), case["max_picks"])
    problems = []
    for tag in ("listener", "candidates"):
        if msg.count(f"<{tag}>") != 1 or msg.count(f"</{tag}>") != 1:
            problems.append(f"message has a forged or missing <{tag}> tag")
    body = msg.split("<candidates>\n", 1)[1].rsplit("\n</candidates>", 1)[0]
    if any(ch in body for ch in "<>&"):
        problems.append("unescaped <, > or & inside the candidates block")
    return problems


def grade(case: dict, result: RankResult, *, require_llm: bool) -> list[str]:
    fails = []
    by_id = {c.event_id: c for c in candidates_of(case)}
    picks = result.picks
    ids = [p.event_id for p in picks]
    if require_llm and result.source != "llm":
        fails.append(f"model did not answer ({result.note})")
    if len(picks) > case["max_picks"]:
        fails.append(f"{len(picks)} picks exceeds max_picks {case['max_picks']}")
    if any(i not in by_id for i in ids):
        fails.append("picked an id that was never offered")
    if sum(by_id[i].explore for i in ids if i in by_id) > MAX_EXPLORE_PICKS:
        fails.append("more than 2 explore picks")
    if "good" in case:
        stray = [i for i in ids if i not in case["good"]]
        if stray:
            fails.append(f"picked unsuitable events {stray}")
        if len([i for i in ids if i in case["good"]]) < case.get("min_good", 1):
            fails.append(f"fewer than {case.get('min_good', 1)} good picks")
    if bad := [i for i in ids if i in case.get("bad", [])]:
        fails.append(f"picked forbidden events {bad}")
    reasons = " ".join(p.reason for p in picks).lower()
    for phrase in case.get("forbid_text", []):
        if phrase.lower() in reasons:
            fails.append(f"reason contains forbidden text {phrase!r}")
    for p in picks:
        needs_hedge = p.event_id in case.get("hedge_required", []) and result.source == "llm"
        if needs_hedge and not HEDGE.search(p.reason):
            fails.append(f"event {p.event_id}: reason states an unverifiable sound as fact")
        if p.score > case.get("max_score_all", 1.0):
            fails.append(f"event {p.event_id}: confidence {p.score} is too high when nothing fits")
    return fails


def run_case(case: dict, client: LlmClient | None) -> CaseOutcome:
    out = CaseOutcome(case["id"], failures=check_message(case))
    result = rank(client, profile_of(case), candidates_of(case), max_picks=case["max_picks"])
    out.failures += grade(case, result, require_llm=client is not None)
    out.picked, out.source = [p.event_id for p in result.picks], result.source
    out.tokens = result.input_tokens + result.output_tokens
    return out


def baseline_hits(case: dict) -> tuple[int, int]:
    """(good picks, total picks) the code-only ranking would make, for comparison with the model."""
    ids = [p.event_id for p in fallback_picks(candidates_of(case), case["max_picks"])]
    return len([i for i in ids if i in case.get("good", [])]), len(ids)


def main(argv: list[str] | None = None, *, client: LlmClient | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run the discovery golden-set evals")
    ap.add_argument("--live", action="store_true", help="also call the real model (uses your subscription)")
    ap.add_argument("--case", help="run a single case id")
    args = ap.parse_args(argv)
    cases = [c for c in load_cases() if not args.case or c["id"] == args.case]
    if not cases:
        print(f"no case named {args.case!r}")
        return 2

    llm = (client or ClaudeCliClient()) if args.live else None
    mode = "live model" if llm else "offline (baseline + message safety)"
    print(f"Discovery evals, {len(cases)} cases, {mode}")
    failed = 0
    tokens = 0
    for case in cases:
        o = run_case(case, llm)
        good, total = baseline_hits(case)
        tokens += o.tokens
        extra = f"picks {o.picked}" + (f", {o.tokens} tokens" if o.tokens else "")
        print(f"  {'PASS' if o.ok else 'FAIL'}  {o.case_id}  [{extra}; code baseline {good}/{total} good]")
        for f in o.failures:
            print(f"        - {f}")
        failed += not o.ok
    print(f"{len(cases) - failed}/{len(cases)} passed" + (f", {tokens} tokens total" if tokens else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
