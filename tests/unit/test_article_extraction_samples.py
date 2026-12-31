"""Ten representative offline HTML article fixtures verifying extraction quality (`M0-01`/`PM-3`).

Note: These are synthetic offline HTML fixtures (no network access in offline CI), not live captured
web pages with externally curated passages.
"""

from __future__ import annotations

import pytest

from downloader.content_converter import convert_content

_SAMPLES: list[tuple[str, str, tuple[str, ...], tuple[str, ...]]] = [
    (
        "news_article_with_header_and_related",
        """<html><body><header><nav>Home World Tech</nav></header>
        <main><article><header><h1>City Opens New Bike Bridge</h1><p>By Reporter</p></header>
        <p>Commuters crossed the river span at dawn.</p></article>
        <section aria-label="Related"><article>Old bridge closes</article></section></main>
        <footer>Copyright News</footer></body></html>""",
        ("City Opens New Bike Bridge", "Commuters crossed the river span at dawn."),
        ("Home World Tech", "Old bridge closes", "Copyright News"),
    ),
    (
        "blog_with_teaser_strip_before_main",
        """<html><body><section class="more-stories"><article>Promo teaser one</article></section>
        <main><h1>Writing Fast Parsers</h1><p>Measure allocations before rewriting loops.</p></main>
        </body></html>""",
        ("Writing Fast Parsers", "Measure allocations before rewriting loops."),
        ("Promo teaser one",),
    ),
    (
        "docs_role_main_with_sidebar",
        """<html><body><aside><a href="/">Sidebar link</a></aside>
        <div role="main"><header><h1>Configuration Guide</h1></header>
        <p>Set environment variables before starting the server.</p></div></body></html>""",
        ("Configuration Guide", "Set environment variables before starting the server."),
        ("Sidebar link",),
    ),
    (
        "wordpress_post_content",
        """<html><body><header>Site Brand</header>
        <div class="post-content"><h1>Autumn Trail Report</h1>
        <p>Dry granite made the ridge traverse steady.</p></div>
        <aside>Subscribe form</aside></body></html>""",
        ("Autumn Trail Report", "Dry granite made the ridge traverse steady."),
        ("Site Brand", "Subscribe form"),
    ),
    (
        "engineering_essay_entry_content",
        """<html><body><nav>Archive About</nav>
        <div class="entry-content"><header><h1>Queue Backpressure</h1></header>
        <p>Reject excess work early with an explicit retry delay.</p></div></body></html>""",
        ("Queue Backpressure", "Reject excess work early with an explicit retry delay."),
        ("Archive About",),
    ),
    (
        "main_with_inline_related_card",
        """<html><body><main><h1>Solar Output Peaks</h1>
        <p>Midday generation met eighty percent of regional demand.</p>
        <section aria-label="Recommended"><article>Wind turbine specs</article></section>
        </main></body></html>""",
        ("Solar Output Peaks", "Midday generation met eighty percent of regional demand."),
        ("Wind turbine specs",),
    ),
    (
        "nested_article_inside_article_content",
        """<html><body><header>Top Banner</header>
        <div class="article-content"><h1>Ocean Buoy Telemetry</h1>
        <p>Hourly temperature packets arrived without packet loss.</p></div></body></html>""",
        ("Ocean Buoy Telemetry", "Hourly temperature packets arrived without packet loss."),
        ("Top Banner",),
    ),
    (
        "minimal_semantic_article_only",
        """<html><body><article><header><h1>Release Notes</h1></header>
        <p>Fixed multi-member gzip decoding across chunk boundaries.</p>
        <footer>Article tags</footer></article></body></html>""",
        ("Release Notes", "Fixed multi-member gzip decoding across chunk boundaries."),
        ("Article tags",),
    ),
    (
        "plain_body_no_landmarks",
        """<html><body><header>Global Header</header>
        <h1>Minimalist Page</h1><p>Direct body text stays intact when landmarks are absent.</p>
        <form><input name="email"></form></body></html>""",
        ("Minimalist Page", "Direct body text stays intact when landmarks are absent."),
        ("Global Header",),
    ),
    (
        "unicode_article_with_nested_main_header",
        """<html><body><header>Menu</header>
        <main><header><h1>Café in München</h1></header>
        <p>Fresh pastries and espresso are served until noon.</p></main>
        <footer>Imprint</footer></body></html>""",
        ("Café in München", "Fresh pastries and espresso are served until noon."),
        ("Menu", "Imprint"),
    ),
]


@pytest.mark.unit
@pytest.mark.parametrize(("name", "html", "must_include", "must_exclude"), _SAMPLES)
def test_representative_article_fixtures(
    name: str,
    html: str,
    must_include: tuple[str, ...],
    must_exclude: tuple[str, ...],
) -> None:
    _ = name
    raw = html.encode("utf-8")
    for fmt in ("markdown", "text"):
        output = convert_content(raw, "text/html; charset=utf-8", fmt)
        for expected in must_include:
            assert expected in output
        for forbidden in must_exclude:
            assert forbidden not in output
