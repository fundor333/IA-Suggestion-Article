"""Text and URL normalisation.

The same article reaches gazzetta from different places (FreshRSS, appletune, the blogs),
often with tracking parameters or slightly different URLs and in different markups
(HTML, Markdown, plain text). These helpers make them comparable.
"""

from __future__ import annotations

import re
import warnings
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from bs4 import BeautifulSoup, MarkupResemblesLocatorWarning

_TRACKING_PARAMS = frozenset(
    {
        "_hsenc",
        "_hsmi",
        "dclid",
        "fbclid",
        "gclid",
        "igshid",
        "mc_cid",
        "mc_eid",
        "mkt_tok",
        "ref",
        "ref_src",
        "yclid",
    }
)
_TRACKING_PREFIXES = ("utm_", "pk_", "mtm_")
_DEFAULT_PORTS = {"http": 80, "https": 443}

_WHITESPACE = re.compile(r"\s+")
# get_text(" ") puts a space between inline tags, also before punctuation: "cosplay , manga".
_SPACE_BEFORE_PUNCTUATION = re.compile(r"\s+([,.;:!?)\]])")
_MARKDOWN_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"```.*?```", re.DOTALL), " "),  # fenced code blocks
    (re.compile(r"!\[([^\]]*)\]\([^)]*\)"), r"\1"),  # images -> alt text
    (re.compile(r"\[([^\]]+)\]\([^)]*\)"), r"\1"),  # links -> link text
    (re.compile(r"<[^>]+>"), " "),  # inline HTML tags
    (re.compile(r"^\s{0,3}(?:#{1,6}|>+|[-*+]|\d+[.)])\s+", re.MULTILINE), ""),  # block markers
    (re.compile(r"(\*{1,3}|_{1,3}|`{1,3}|~~)"), ""),  # emphasis and inline code markers
)

# Pages that a fetcher sometimes saves instead of the real article.
JUNK_TITLES = frozenset(
    {
        "403 forbidden",
        "404 not found",
        "access denied",
        "attention required! | cloudflare",
        "example domain",
        "just a moment...",
        "page not found",
        "rate limit exceeded.",
    }
)


def _is_tracking_param(key: str, value: str) -> bool:
    lowered = key.lower()
    if lowered in _TRACKING_PARAMS or lowered.startswith(_TRACKING_PREFIXES):
        return True
    # Medium-style "?source=rss----abc" is tracking, other "source" values may not be.
    return lowered == "source" and value.lower().startswith("rss")


def canonicalize_url(url: str) -> str:
    """Normalise a URL so the same article gets the same key across sources.

    The scheme becomes ``https``, the host is lower-cased without ``www.``, tracking
    parameters and fragments are removed, the remaining query is sorted and a trailing
    slash is dropped. The result is a matching key, not a URL to visit.

    Args:
        url: Any absolute URL.

    Returns:
        The canonical form, or an empty string when ``url`` is blank.
    """
    url = url.strip()
    if not url:
        return ""
    parts = urlsplit(url)
    scheme = parts.scheme.lower() or "https"
    if scheme == "http":
        scheme = "https"
    host = (parts.hostname or "").lower().removeprefix("www.")
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = host if port in (None, _DEFAULT_PORTS.get(scheme), 80) else f"{host}:{port}"
    path = re.sub(r"/{2,}", "/", parts.path or "/")
    if len(path) > 1:
        path = path.rstrip("/")
    query = sorted(
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not _is_tracking_param(key, value)
    )
    return urlunsplit((scheme, netloc, path, urlencode(query), ""))


def domain_of(url: str) -> str:
    """Return the host of ``url`` without ``www.`` (empty string when there is none)."""
    return (urlsplit(url.strip()).hostname or "").lower().removeprefix("www.")


def normalize_whitespace(text: str) -> str:
    """Collapse every run of whitespace to a single space and trim the ends."""
    return _WHITESPACE.sub(" ", text).strip()


def html_to_text(html: str) -> str:
    """Turn an HTML fragment into readable plain text."""
    if not html or not html.strip():
        return ""
    with warnings.catch_warnings():
        # Short excerpts that look like file names or URLs trigger a harmless warning.
        warnings.simplefilter("ignore", MarkupResemblesLocatorWarning)
        soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript", "iframe", "svg", "form"]):
        tag.decompose()
    return _SPACE_BEFORE_PUNCTUATION.sub(r"\1", normalize_whitespace(soup.get_text(" ")))


def markdown_to_text(markdown: str) -> str:
    """Strip the most common Markdown syntax, keeping the words a reader would see."""
    text = markdown or ""
    for pattern, replacement in _MARKDOWN_RULES:
        text = pattern.sub(replacement, text)
    return normalize_whitespace(text)


def title_from_url(url: str) -> str:
    """Build a readable title from the last path segment, e.g. ``/my-best-pen/`` -> ``my best pen``."""
    path = urlsplit(url).path.rstrip("/")
    slug = path.rsplit("/", 1)[-1] if path else ""
    slug = re.sub(r"\.(html?|php|aspx?)$", "", slug)
    return normalize_whitespace(re.sub(r"[-_+]+", " ", slug)) or domain_of(url)


def clean_title(title: str, url: str) -> str:
    """Return a usable title, replacing anti-bot and error page titles with one derived from the URL."""
    title = normalize_whitespace(title or "")
    if not title or title.lower() in JUNK_TITLES:
        return title_from_url(url)
    return title


def embedding_text(title: str, body: str, max_chars: int) -> str:
    """Build the text that gets embedded: the title followed by the beginning of the body.

    Positives and candidates go through the same function and the same ``max_chars``
    cut, so a saved full-length article and a feed excerpt stay comparable.
    """
    title = normalize_whitespace(title)
    body = normalize_whitespace(body)
    if title and body.lower().startswith(title.lower()):
        body = body[len(title) :].lstrip(" -\u2013\u2014:|.")
    text = f"{title}. {body}" if title and body else title or body
    return text[:max_chars]
