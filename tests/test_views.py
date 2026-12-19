from datetime import datetime
from types import SimpleNamespace

from concerts.views import ATTRIBUTION, render_alerts


def alert(**ev):
    event = SimpleNamespace(
        artist_name="Band",
        venue="The Venue",
        city="Seattle",
        starts_at=datetime(2026, 12, 20, 20),
        url="https://tix.example/1?utm_source=jambase",
        **ev,
    )
    return SimpleNamespace(id=1, event=event, reason="Band (headliner)")


def test_attribution_is_always_shown_even_when_empty():
    assert "Concert data by" in render_alerts([]) and "jambase.com" in render_alerts([])
    assert ATTRIBUTION in render_alerts([alert()])
    assert 'rel="nofollow' in ATTRIBUTION


def test_ticket_url_is_rendered_unmodified_with_nofollow():
    html = render_alerts([alert()])
    assert 'href="https://tix.example/1?utm_source=jambase"' in html
    assert 'rel="nofollow noopener">Tickets' in html


def test_untrusted_text_is_escaped():
    a = alert()
    a.event.artist_name = "<script>alert(1)</script>"
    a.event.venue = '"><img src=x onerror=alert(1)>'
    a.reason = "<b>x</b>"
    html = render_alerts([a])
    assert "<script>" not in html and "<img" not in html and "<b>x</b>" not in html
    assert "&lt;script&gt;" in html


def test_non_http_ticket_urls_are_not_linked():
    for bad in ("javascript:alert(1)", "data:text/html,x", "//evil.example", None):
        a = alert()
        a.event.url = bad
        assert "tickets</a>" not in render_alerts([a])


def test_quotes_in_url_cannot_break_out_of_the_attribute():
    a = alert()
    a.event.url = 'https://tix.example/" onmouseover="alert(1)'
    html = render_alerts([a])
    assert 'onmouseover="alert' not in html and "&quot;" in html
