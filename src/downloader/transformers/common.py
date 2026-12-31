"""Shared HTML main-content extraction and tag-stripping helpers."""

from __future__ import annotations

import re

from bs4 import BeautifulSoup, Tag

DEFAULT_STRIP_TAGS: tuple[str, ...] = (
    "script",
    "style",
    "nav",
    "footer",
    "aside",
    "menu",
    "form",
    "iframe",
    "noscript",
)

MAIN_LANDMARK_SELECTORS: tuple[str, ...] = ("main", '[role="main"]')

MAIN_CONTENT_SELECTORS: tuple[str, ...] = (
    "main",
    '[role="main"]',
    "article",
    ".post-content",
    ".entry-content",
    ".article-content",
    ".content",
)

_STORY_HEADER_ANCESTOR_CLASSES = frozenset({"post-content", "entry-content", "article-content"})
_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_RELATED_LABEL_RE = re.compile(
    r"\b(related|more\s+stories|recommended|read\s+next|trending|promo|up\s+next)\b",
    re.IGNORECASE,
)


def _tag_classes(tag: Tag) -> set[str]:
    raw = tag.get("class")
    if isinstance(raw, list):
        return {str(cls).lower() for cls in raw}
    if isinstance(raw, str):
        return {part.lower() for part in raw.split()}
    return set()


def _is_primary_landmark(tag: Tag) -> bool:
    role = tag.get("role")
    return tag.name == "main" or (isinstance(role, str) and role.strip().lower() == "main")


def _is_story_header(header: Tag) -> bool:
    """Keep `<header>` when nested inside a story container rather than acting as site chrome."""
    has_heading = header.find(_HEADING_TAGS) is not None
    for parent in header.parents:
        if not isinstance(parent, Tag):
            continue
        if parent.name in {"article", "main"} or _is_primary_landmark(parent):
            return True
        classes = _tag_classes(parent)
        if classes & _STORY_HEADER_ANCESTOR_CLASSES:
            return True
        if "content" in classes and has_heading:
            return True
    return False


def _is_related_container(tag: Tag) -> bool:
    label_parts = [str(tag.get("aria-label") or ""), str(tag.get("id") or "")]
    label_parts.extend(_tag_classes(tag))
    combined = " ".join(label_parts).replace("-", " ").replace("_", " ")
    return bool(_RELATED_LABEL_RE.search(combined))


def _is_inside_related(tag: Tag, boundary: Tag) -> bool:
    return _is_related_container(tag) or any(
        isinstance(anc, Tag) and anc is not boundary and _is_related_container(anc)
        for anc in tag.parents
    )


def _has_own_story_element(container: Tag) -> bool:
    for el in container.find_all(("h1", "p")):
        if not any(
            isinstance(anc, Tag) and anc is not container and anc.name == "article"
            for anc in el.parents
        ):
            if el.get_text(" ", strip=True):
                return True
    return False


def _score_candidate(node: Tag, *, prefer_landmark: bool = False) -> tuple[int, int, int, int]:
    text_len = len(node.get_text(" ", strip=True))
    if text_len == 0:
        return (0, 0, 0, 0)
    has_h1 = 1 if node.find("h1") is not None else 0
    has_heading = 1 if (has_h1 or node.find("h2") is not None) else 0
    has_p = 1 if node.find("p") is not None else 0
    landmark_bonus = 200 if (prefer_landmark and _is_primary_landmark(node)) else 0
    related_penalty = -300 if _is_related_container(node) else 0
    score = (
        text_len
        + (120 * has_h1)
        + (60 * has_heading)
        + (80 * has_p)
        + landmark_bonus
        + related_penalty
    )
    return (1 if has_h1 or has_p else 0, score, has_h1, text_len)


def _select_within_landmark(landmark: Tag) -> Tag:
    """Resolve `<main>` vs nested `<article>` cards without picking related-story teasers."""
    nested_articles = [art for art in landmark.find_all("article") if art.get_text(" ", strip=True)]
    if not nested_articles:
        return landmark

    if _has_own_story_element(landmark):
        for art in nested_articles:
            if art.find("h1") is None and _is_inside_related(art, landmark):
                parent = art.parent
                art.decompose()
                if (
                    isinstance(parent, Tag)
                    and parent is not landmark
                    and _is_related_container(parent)
                    and not parent.get_text(" ", strip=True)
                ):
                    parent.decompose()
        return landmark

    top_articles = [
        art
        for art in nested_articles
        if not any(
            isinstance(anc, Tag) and anc is not landmark and anc.name == "article"
            for anc in art.parents
        )
    ]
    return max(top_articles, key=lambda art: _score_candidate(art))


def _strip_site_chrome(soup: BeautifulSoup) -> None:
    for tag in soup(list(DEFAULT_STRIP_TAGS)):
        tag.decompose()
    for header in list(soup.find_all("header")):
        if not _is_story_header(header):
            header.decompose()


def _pick_best_content_node(soup: BeautifulSoup) -> Tag | None:
    landmarks = [
        node
        for selector in MAIN_LANDMARK_SELECTORS
        for node in soup.select(selector)
        if node.get_text(" ", strip=True)
    ]
    if landmarks:
        chosen = max(landmarks, key=lambda node: _score_candidate(node, prefer_landmark=True))
        return _select_within_landmark(chosen)

    candidates: dict[int, Tag] = {}
    for selector in MAIN_CONTENT_SELECTORS:
        for node in soup.select(selector):
            if node.get_text(" ", strip=True):
                candidates.setdefault(id(node), node)
    return max(candidates.values(), key=_score_candidate) if candidates else None


def extract_main_content_node(html: str | bytes | BeautifulSoup | Tag) -> BeautifulSoup | Tag:
    """Parse HTML once (unless already parsed), strip site chrome, and return the primary node."""
    if isinstance(html, (BeautifulSoup, Tag)):
        return html

    decoded = html.decode("utf-8", errors="replace") if isinstance(html, bytes) else html
    soup = BeautifulSoup(decoded, "lxml")
    _strip_site_chrome(soup)
    chosen = _pick_best_content_node(soup)
    if chosen is not None:
        return chosen

    body = soup.find("body")
    return body if isinstance(body, Tag) else soup
