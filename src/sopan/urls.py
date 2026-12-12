"""URL normalisation, so the same page is only queued once."""

from __future__ import annotations

import posixpath
from urllib.parse import parse_qsl, quote, unquote, urlencode, urljoin, urlsplit, urlunsplit

DEFAULT_PORTS = {"http": 80, "https": 443}

#: Query parameters that only track where a click came from. Dropping them merges duplicates.
TRACKING_PARAMS = frozenset(
    {"fbclid", "gclid", "dclid", "msclkid", "mc_cid", "mc_eid", "igshid", "yclid", "_hsenc", "_hsmi"}
)

# Characters that stay as-is in a path; everything else is percent-encoded.
_SAFE_PATH = "/:@!$&'()*+,;=-._~%"


def normalize(
    url: str, base: str | None = None, *, strip_tracking: bool = True, sort_query: bool = False
) -> str | None:
    """Return a canonical form of ``url`` (resolved against ``base``), or None if it isn't http(s).

    - lowercases the scheme and host, and turns an internationalised host into punycode
    - drops the default port, the fragment and empty ``?``
    - resolves ``.`` and ``..`` segments and gives an empty path a ``/``
    - drops ``utm_*`` and other click-tracking parameters (unless ``strip_tracking=False``)
    - keeps the order of the remaining parameters, since some sites care (``sort_query=True`` sorts them)
    """
    url = url.strip()
    if not url:
        return None
    if base is not None:
        url = urljoin(base, url)
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in DEFAULT_PORTS or not parts.hostname:
        return None
    try:
        host = parts.hostname.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None
    if ":" in host:  # IPv6 literal
        host = f"[{host}]"
    netloc = host if port in (None, DEFAULT_PORTS[scheme]) else f"{host}:{port}"
    if parts.username or parts.password:
        return None  # never crawl URLs that carry credentials

    path = parts.path or "/"
    trailing = path.endswith("/")
    path = posixpath.normpath(path)
    if path.startswith("//"):
        path = "/" + path.lstrip("/")
    if trailing and not path.endswith("/"):
        path += "/"
    path = quote(unquote(path), safe=_SAFE_PATH)

    query = parts.query
    if query and (strip_tracking or sort_query):
        pairs = parse_qsl(query, keep_blank_values=True)
        if strip_tracking:
            pairs = [(k, v) for k, v in pairs if not (k.lower().startswith("utm_") or k.lower() in TRACKING_PARAMS)]
        if sort_query:
            pairs.sort()
        query = urlencode(pairs, doseq=True)
    return urlunsplit((scheme, netloc, path, query, ""))


def origin(url: str) -> str:
    """``scheme://host[:port]`` of a normalised URL: the unit robots.txt and pacing apply to."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def path_and_query(url: str) -> str:
    parts = urlsplit(url)
    return parts.path + ("?" + parts.query if parts.query else "")


def host_matches(host: str, domains: set[str] | frozenset[str]) -> bool:
    """True when ``host`` is one of ``domains`` or a subdomain of one."""
    host = host.lower().rstrip(".")
    return any(host == d or host.endswith("." + d) for d in domains)
