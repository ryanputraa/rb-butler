"""URL normalisation, so the same page is only queued once.

Only normalisations that can't change which resource a URL names are applied (RFC 3986 section 6),
plus dropping fragments and click-tracking parameters. In particular ``%2F`` stays encoded, ``//``
in a path stays, and the query keeps its exact spelling apart from removed parameters.
"""

from __future__ import annotations

import re
import string
from urllib.parse import unquote_plus, urljoin, urlsplit, urlunsplit

import idna

DEFAULT_PORTS = {"http": 80, "https": 443}

#: Query parameters that only track where a click came from. Dropping them merges duplicates.
TRACKING_PARAMS = frozenset(
    {"fbclid", "gclid", "dclid", "msclkid", "mc_cid", "mc_eid", "igshid", "yclid", "_hsenc", "_hsmi"}
)

_UNRESERVED = frozenset(string.ascii_letters + string.digits + "-._~")
_HEX = frozenset(string.hexdigits)
_SUB_DELIMS = "!$&'()*+,;="
#: Characters left as they are in a path and in a query (RFC 3986 ``pchar`` plus ``/`` and ``?``).
PATH_SAFE = _SUB_DELIMS + ":@/"
QUERY_SAFE = _SUB_DELIMS + ":@/?"
_HOST = re.compile(r"[a-z0-9_-]+(\.[a-z0-9_-]+)*")
_IPV6 = re.compile(r"[0-9a-f:.]+")


def normalize_percent_encoding(text: str, safe: str) -> str:
    """Put ``text`` in one canonical percent-encoding.

    ``%XX`` escapes of unreserved characters (letters, digits, ``-._~``) are decoded, other escapes
    get uppercase hex and are kept, so ``%2F`` never turns into a ``/``. Characters that are neither
    unreserved nor in ``safe`` (spaces, quotes, non-ASCII text) are encoded as UTF-8, and a ``%``
    that doesn't start an escape becomes ``%25``.
    """
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "%":
            if i + 2 < n and text[i + 1] in _HEX and text[i + 2] in _HEX:
                decoded = chr(int(text[i + 1 : i + 3], 16))
                out.append(decoded if decoded in _UNRESERVED else "%" + text[i + 1 : i + 3].upper())
                i += 3
                continue
            out.append("%25")
        elif ch in _UNRESERVED or ch in safe:
            out.append(ch)
        else:
            out.append("".join(f"%{b:02X}" for b in ch.encode("utf-8", "surrogatepass")))
        i += 1
    return "".join(out)


def remove_dot_segments(path: str) -> str:
    """Resolve ``.`` and ``..`` in an absolute path as RFC 3986 section 5.2.4 does."""
    segments = path.split("/")
    out: list[str] = []
    for segment in segments:
        if segment == ".":
            continue
        if segment == "..":
            if len(out) > 1:
                out.pop()
            continue
        out.append(segment)
    if segments[-1] in (".", ".."):
        out.append("")
    result = "/".join(out)
    return result if result.startswith("/") else "/" + result


def normalize_host(host: str) -> str | None:
    """Lowercase ASCII form of a host name, or None if it isn't a usable one.

    Internationalised names are encoded with IDNA 2008 and the UTS 46 mapping, as httpx does, so
    the queued URL names the host that is actually contacted. A trailing dot is dropped.
    """
    host = host.lower().rstrip(".")
    if ":" in host:  # IPv6 literal, as urlsplit().hostname gives it: without brackets
        return f"[{host}]" if _IPV6.fullmatch(host) else None
    if not host.isascii():
        try:
            host = idna.encode(host, uts46=True).decode("ascii")
        except idna.IDNAError:
            return None
    return host if _HOST.fullmatch(host) else None


def normalize(
    url: str, base: str | None = None, *, strip_tracking: bool = True, sort_query: bool = False
) -> str | None:
    """Return a canonical form of ``url`` (resolved against ``base``), or None if it isn't http(s).

    - lowercases the scheme and host, and turns an internationalised host into punycode
    - drops the default port, the fragment and an empty ``?``
    - resolves ``.`` and ``..`` segments and gives an empty path a ``/``
    - writes percent-escapes one way (``%7e`` and ``~`` are the same; ``%2F`` and ``/`` are not)
    - drops ``utm_*`` and other click-tracking parameters (unless ``strip_tracking=False``)
    - keeps the order of the remaining parameters, since some sites care (``sort_query=True`` sorts them)
    """
    url = url.strip()
    if not url:
        return None
    try:
        if base is not None:
            url = urljoin(base, url)
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in DEFAULT_PORTS or not parts.hostname:
        return None
    if parts.username is not None or parts.password is not None:
        return None  # never crawl URLs that carry credentials
    host = normalize_host(parts.hostname)
    if host is None:
        return None
    netloc = host if port in (None, DEFAULT_PORTS[scheme]) else f"{host}:{port}"

    path = remove_dot_segments(normalize_percent_encoding(parts.path or "/", PATH_SAFE))

    params = [normalize_percent_encoding(p, QUERY_SAFE) for p in parts.query.split("&") if p]
    if strip_tracking:
        params = [p for p in params if not _is_tracking(p)]
    if sort_query:
        params.sort(key=lambda p: p.partition("=")[::2])
    return urlunsplit((scheme, netloc, path, "&".join(params), ""))


def _is_tracking(param: str) -> bool:
    key = unquote_plus(param.partition("=")[0]).lower()
    return key.startswith("utm_") or key in TRACKING_PARAMS


def origin(url: str) -> str:
    """``scheme://host[:port]`` of a normalised URL: the unit robots.txt applies to."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def host_of(url: str) -> str:
    """The host of a normalised URL without its port: the unit pacing applies to."""
    return urlsplit(url).hostname or ""


def path_and_query(url: str) -> str:
    parts = urlsplit(url)
    return (parts.path or "/") + ("?" + parts.query if parts.query else "")


def host_matches(host: str, domains: set[str] | frozenset[str]) -> bool:
    """True when ``host`` is one of ``domains`` or a subdomain of one."""
    host = host.lower().rstrip(".")
    return any(host == d or host.endswith("." + d) for d in domains)
