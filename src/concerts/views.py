"""HTML for the web UI. Every dynamic value is escaped; ticket links are only emitted for http(s).

Plain server-rendered HTML with one inline stylesheet: no JavaScript, no external assets, so the
page works offline and there is nothing to load from third parties.
"""

from __future__ import annotations

from collections.abc import Iterable
from html import escape

from .db import Notification
from .playlist import key_for
from .taxonomy import TasteSummary, label_for

# JamBase requires visible credit once its data is shown to users, linked with rel=nofollow.
ATTRIBUTION = (
    '<p class="credit">Concert data by <a href="https://www.jambase.com" rel="nofollow noopener">'
    "JamBase</a></p>"
)

CSS = """
:root{--bg:#f5f6f8;--card:#fff;--text:#16181d;--muted:#667085;--line:#e4e7ec;--accent:#1db954;
--accent-ink:#0b5d2a;--chip:#eef1f5;--date:#16181d;--date-ink:#fff}
@media (prefers-color-scheme:dark){:root{--bg:#0f1115;--card:#181b21;--text:#eceff4;--muted:#98a2b3;
--line:#2a2f38;--accent:#2fd36b;--accent-ink:#9ef0bd;--chip:#232831;--date:#2a2f38;--date-ink:#eceff4}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:16px/1.5 system-ui,-apple-system,"Segoe UI",
Roboto,sans-serif}
main{max-width:820px;margin:0 auto;padding:28px 18px 56px}
header.top{display:flex;align-items:baseline;justify-content:space-between;gap:12px;flex-wrap:wrap;
margin-bottom:22px}
header.top h1{margin:0;font-size:1.55rem;letter-spacing:-.01em}
header.top .sub{color:var(--muted);font-size:.9rem}
a.plink{font-weight:600;color:var(--accent,#1db954)}
a{color:var(--accent-ink)}
section.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px 20px;
margin:0 0 18px}
section.card h2{margin:0 0 4px;font-size:1.1rem}
section.card .lede{margin:0 0 12px;color:var(--muted);font-size:.9rem}
ul.shows{list-style:none;margin:0;padding:0}
li.show{display:flex;gap:14px;padding:14px 0;border-top:1px solid var(--line)}
li.show:first-child{border-top:0}
.date{flex:none;width:52px;height:56px;border-radius:10px;background:var(--date);color:var(--date-ink);
display:flex;flex-direction:column;align-items:center;justify-content:center;line-height:1.1}
.date .m{font-size:.68rem;text-transform:uppercase;letter-spacing:.08em;opacity:.85}
.date .d{font-size:1.35rem;font-weight:700}
.info{flex:1;min-width:0}
.info .artist{font-weight:650;font-size:1.02rem}
.info .where{color:var(--muted);font-size:.9rem}
.info .why{margin-top:4px;font-size:.92rem}
.badge{display:inline-block;margin-top:5px;padding:1px 9px;border-radius:99px;background:var(--chip);
font-size:.8rem;color:var(--muted)}
.row{display:flex;gap:8px;align-items:center;margin-top:9px;flex-wrap:wrap}
a.btn,button{font:inherit;font-size:.85rem;cursor:pointer;border:1px solid var(--line);background:var(--card);
color:var(--text);border-radius:8px;padding:3px 11px;text-decoration:none}
a.btn.primary{background:var(--accent);border-color:var(--accent);color:#06210f;font-weight:600}
button:hover,a.btn:hover{border-color:var(--accent)}
button[aria-pressed=true]{background:var(--accent);border-color:var(--accent);color:#06210f}
form.fb{display:inline;margin:0}
button.pl[aria-pressed=true]{background:var(--accent);border-color:var(--accent);color:#06210f}
.flash{margin:6px 0 0;font-size:.88rem;color:var(--muted)}
.sim{display:block;color:var(--muted);font-size:.86rem;margin-top:2px}
ul.bars{list-style:none;margin:6px 0 0;padding:0}
ul.bars li{display:grid;grid-template-columns:150px 1fr 44px;gap:10px;align-items:center;padding:4px 0;
font-size:.92rem}
ul.bars .bar{height:8px;border-radius:99px;background:var(--chip);overflow:hidden}
ul.bars .bar i{display:block;height:100%;background:var(--accent);border-radius:99px}
ul.bars .pct{text-align:right;color:var(--muted);font-variant-numeric:tabular-nums}
ul.bars li.unk .lab{color:var(--muted)}
ul.bars li.unk .bar i{background:var(--muted);opacity:.5}
details.more{margin-top:12px}
details.more summary{cursor:pointer;color:var(--muted);font-size:.88rem}
.chips{display:flex;flex-wrap:wrap;gap:7px;margin:8px 0 0;padding:0;list-style:none}
.chips li{background:var(--chip);border-radius:99px;padding:3px 12px;font-size:.88rem}
.chips li small{color:var(--muted)}
.empty{color:var(--muted);margin:6px 0 0}
.note{color:var(--muted);font-size:.84rem;margin:12px 0 0}
.credit,footer{color:var(--muted);font-size:.8rem;text-align:center;margin:24px 0 0}
.hero{text-align:center;padding:72px 0}
.hero h1{font-size:2rem;margin:0 0 8px}
.hero p{color:var(--muted);margin:0 0 24px}
.err{border-left:4px solid #d92d20}
"""


def page(title: str, body: str) -> str:
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{escape(title)}</title><style>{CSS}</style></head><body><main>{body}</main></body></html>"
    )


def render_home() -> str:
    return page(
        "Concert finder",
        '<div class="hero"><h1>Concert finder</h1>'
        "<p>Connect Spotify to see local shows by artists you love, "
        "and discover ones you do not know yet.</p>"
        '<a class="btn primary" href="/auth/login">Connect Spotify</a></div>',
    )


def render_error(title: str, message: str) -> str:
    return page(
        title, f'<section class="card err"><h2>{escape(title)}</h2><p>{escape(message)}</p></section>'
    )


def _safe_url(url: str | None) -> str | None:
    """Only http(s) URLs are linked (blocks javascript: and data: URLs). Returned unmodified otherwise."""
    if url and url.lower().startswith(("https://", "http://")):
        return url
    return None


def _date_block(e) -> str:
    return (
        f'<div class="date"><span class="m">{e.starts_at:%b}</span>'
        f'<span class="d">{e.starts_at:%d}</span></div>'
    )


def _where(e) -> str:
    return escape(", ".join(x for x in (e.venue, e.city) if x))


def _tickets(e) -> str:
    url = _safe_url(e.url)
    if not url:
        return ""
    return f'<a class="btn" href="{escape(url, quote=True)}" rel="nofollow noopener">Tickets</a>'


def _playlist_button(n: Notification, csrf: str, in_playlist: set[str]) -> str:
    """One button: adds this show's artist to the listener's playlist, or (if already in) removes them."""
    if not csrf:
        return ""
    on = key_for(n) in in_playlist
    return (
        f'<form class="fb" method="post" action="/playlist/{n.id}">'
        f'<input type="hidden" name="csrf" value="{escape(csrf, quote=True)}">'
        f'<input type="hidden" name="action" value="{"remove" if on else "add"}">'
        f'<button class="pl" type="submit" aria-pressed="{str(on).lower()}" '
        f'title="{"Remove from your playlist" if on else "Add this artist to your playlist"}">'
        f"{'✓ In playlist' if on else '+ Playlist'}</button></form>"
    )


def _flash_for(n: Notification, flash: tuple[int, str] | None) -> str:
    if flash and flash[0] == n.id:
        return f'<div class="flash" role="status">{escape(flash[1])}</div>'
    return ""


def render_suggestions(
    items: Iterable[Notification],
    csrf: str,
    *,
    credit: bool = True,
    in_playlist: set[str] | None = None,
    flash: tuple[int, str] | None = None,
) -> str:
    """Suggested shows with the model's one-line reason and thumbs up/down. The reason is model
    output derived from third-party text, so it is escaped like everything else."""
    rows = []
    for n in items:
        e = n.event
        # Clicking the button that is already active undoes it ("clear"), so a mistaken 👍 is reversible.
        buttons = "".join(
            f'<form class="fb" method="post" action="/feedback/{n.id}">'
            f'<input type="hidden" name="csrf" value="{escape(csrf, quote=True)}">'
            f'<input type="hidden" name="value" value="{"clear" if n.feedback == value else value}">'
            f'<button type="submit" aria-pressed="{str(n.feedback == value).lower()}" '
            f'title="{"Undo" if n.feedback == value else title}">{label}</button>'
            "</form>"
            for value, label, title in (("liked", "👍", "Good suggestion"), ("rejected", "👎", "Not for me"))
        )
        why = f'<div class="why">{escape(n.reason)}</div>' if n.reason else ""
        why += _similar_line(n.similar)
        # The suggestion may be about a support act: name that artist, and say who headlines.
        subject = n.subject or e.artist_name
        bill = (
            f" · with {escape(e.artist_name)}"
            if n.subject and n.subject.casefold() != e.artist_name.casefold()
            else ""
        )
        rows.append(
            f'<li class="show" id="show-{n.id}">{_date_block(e)}<div class="info">'
            f'<div class="artist">{escape(subject)}</div>'
            f'<div class="where">{e.starts_at:%A} · {_where(e)}{bill}</div>{why}'
            f'<div class="row">{_tickets(e)}{_playlist_button(n, csrf, in_playlist or set())}{buttons}</div>'
            f"{_flash_for(n, flash)}</div></li>"
        )
    if not rows:
        return '<p class="empty">No suggestions yet. They are generated by the weekly discovery run.</p>'
    return (
        f'<ul class="shows">{"".join(rows)}</ul>'
        '<p class="note">Suggested by an AI model from your listening and the local listings. Where it '
        "says the sound is unverified, it is a genre match only.</p>" + (ATTRIBUTION if credit else "")
    )


def _similar_line(similar: object) -> str:
    """'Sounds like artists you play: A, B' (stored names come from the listener's own artists)."""
    names = [s for s in similar if isinstance(s, str) and s] if isinstance(similar, list) else []
    if not names:
        return ""
    return f'<div class="sim">Sounds like artists you play: {escape(", ".join(names[:3]))}</div>'


def render_alerts(
    alerts: Iterable[Notification],
    *,
    credit: bool = True,
    csrf: str = "",
    in_playlist: set[str] | None = None,
    flash: tuple[int, str] | None = None,
) -> str:
    items = []
    for n in alerts:
        e = n.event
        why = f'<span class="badge">You listen to {escape(n.reason)}</span>' if n.reason else ""
        tickets = _tickets(e)
        actions = tickets + _playlist_button(n, csrf, in_playlist or set())
        items.append(
            f'<li class="show" id="show-{n.id}">{_date_block(e)}<div class="info">'
            f'<div class="artist">{escape(e.artist_name)}</div>'
            f'<div class="where">{e.starts_at:%A} · {_where(e)}</div>{why}'
            + (f'<div class="row">{actions}</div>' if actions else "")
            + f"{_flash_for(n, flash)}</div></li>"
        )
    tail = ATTRIBUTION if credit else ""
    if not items:
        return '<p class="empty">No upcoming shows from artists you listen to yet.</p>' + tail
    return f'<ul class="shows">{"".join(items)}</ul>' + tail


def render_playlist_bar(url: str | None, artist: str = "") -> str:
    """Header button that opens the listener's Spotify playlist. Shown whenever one exists, and names the
    artist it currently holds (or says it is empty)."""
    safe = _safe_url(url)
    if not safe:
        return ""
    label = f"Open your playlist: {escape(artist)}" if artist else "Open your playlist (empty)"
    return (
        f'<a class="plink" href="{escape(safe, quote=True)}" target="_blank" rel="noopener">{label} ↗</a> · '
    )


def render_dashboard(
    *,
    name: str,
    alerts_html: str,
    suggestions_html: str,
    artists: list[dict],
    genres: list[tuple[str, float]],
    genre_note: bool,
    artist_count: int,
    playlist_bar: str = "",
    taste: TasteSummary | None = None,
) -> str:
    artist_chips = "".join(
        f"<li>{escape(a['name'])}{' ★' if a['followed'] else ''}"
        + (f" <small>{escape(', '.join(a['genres'][:2]))}</small>" if a["genres"] else "")
        + "</li>"
        for a in artists
    )
    genre_chips = "".join(f"<li>{escape(g)}</li>" for g, _ in genres)
    note = (
        '<p class="note">Spotify returned no genre data, so genre-based matching relies on other sources.</p>'
        if genre_note
        else ""
    )
    body = (
        f'<header class="top"><h1>Hi {escape(name)}</h1>'
        f'<span class="sub">{playlist_bar}{artist_count} artists in your profile · '
        '<a href="/dashboard?refresh=1">Refresh now</a></span></header>'
        '<section class="card"><h2>Playing near you</h2>'
        '<p class="lede">Shows by artists you already listen to. '
        "Press + Playlist to hear one: it puts their songs in your playlist.</p>"
        f"{alerts_html}</section>"
        '<section class="card"><h2>You might like</h2>'
        '<p class="lede">Artists playing nearby that you do not listen to yet. Press + Playlist to '
        "hear them first: it replaces your private Spotify playlist with their songs.</p>"
        f"{suggestions_html}</section>"
        '<section class="card"><h2>Your listening</h2>'
        f"{_taste_bars(taste)}"
        '<h2 style="margin-top:16px">Top artists</h2>'
        f'<ul class="chips">{artist_chips}</ul>'
        '<details class="more"><summary>Detailed genres</summary>'
        f'<ul class="chips">{genre_chips}</ul></details>{note}</section>'
        f"<footer>{ATTRIBUTION}</footer>"
    )
    return page("Concert finder", body)


def _taste_bars(taste: TasteSummary | None) -> str:
    """Broad genres as bars with a share of listening, plus an honest line about artists with no genre
    data. People describe their taste as 'hip hop, some pop and jazz', not 'cloud rap'."""
    if not taste or not (taste.shares or taste.uncategorized):
        return ""
    rows = "".join(
        f'<li><span class="lab">{escape(label_for(b))}</span>'
        f'<span class="bar"><i style="width:{max(pct, 1):.0f}%"></i></span>'
        f'<span class="pct">{pct:.0f}%</span></li>'
        for b, pct in taste.shares[:8]
    )
    if taste.uncategorized_pct >= 1:
        rows += (
            '<li class="unk"><span class="lab">Not categorized yet</span>'
            f'<span class="bar"><i style="width:{taste.uncategorized_pct:.0f}%"></i></span>'
            f'<span class="pct">{taste.uncategorized_pct:.0f}%</span></li>'
        )
    names = ", ".join(escape(n) for n in taste.uncategorized[:8])
    more = f" and {len(taste.uncategorized) - 8} more" if len(taste.uncategorized) > 8 else ""
    unknown = (
        f'<p class="note">No genre information found for {names}{more}, so they are not counted above.</p>'
        if taste.uncategorized
        else ""
    )
    return (
        '<p class="lede">Your taste at a glance, as a share of what you listen to.</p>'
        f'<ul class="bars">{rows}</ul>{unknown}'
    )
