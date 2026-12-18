"""HTML fragments. Every dynamic value is escaped; ticket links are only emitted for http(s)."""

from __future__ import annotations

from collections.abc import Iterable
from html import escape

from .db import Notification

# JamBase requires visible credit once its data is shown to users, linked with rel=nofollow.
ATTRIBUTION = (
    '<p><small>Concert data by <a href="https://www.jambase.com" rel="nofollow noopener">JamBase</a>'
    "</small></p>"
)


def _safe_url(url: str | None) -> str | None:
    """Only http(s) URLs are linked (blocks javascript: and data: URLs). Returned unmodified otherwise."""
    if url and url.lower().startswith(("https://", "http://")):
        return url
    return None


def render_alerts(alerts: Iterable[Notification]) -> str:
    items = []
    for n in alerts:
        e = n.event
        where = ", ".join(x for x in (e.venue, e.city) if x)
        text = f"{e.starts_at:%a %b %d}: <strong>{escape(e.artist_name)}</strong>"
        if where:
            text += f" at {escape(where)}"
        if n.reason:
            text += f" <small>(you listen to {escape(n.reason)})</small>"
        url = _safe_url(e.url)
        if url:
            text += f' <a href="{escape(url, quote=True)}" rel="nofollow noopener">tickets</a>'
        items.append(f"<li>{text}</li>")
    if not items:
        return "<p>No upcoming shows from artists you listen to yet.</p>" + ATTRIBUTION
    return f"<ul>{''.join(items)}</ul>" + ATTRIBUTION
