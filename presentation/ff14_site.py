"""Reviewed FF14 official news site rules. Never load selectors or hosts from DLCs."""

import json
import re
from urllib.parse import parse_qs, urlsplit

OWNER = "ff14/ff14"
_IMAGE_HOSTS = ("ffstatic.web.sdo.com", "fu2.sdo.com", "fu5.web.sdo.com")
ARTICLE = re.compile(
    r"https://ff\.web\.sdo\.com/web8/index\.html#/newstab/newscont/[1-9][0-9]{0,11}\Z"
)

BODY_READY = """() => {
                            const body = document.querySelector('.newcontbox');
                            return body && (body.innerText.trim() || body.querySelector('img'))
                              && document.querySelector('.newstitle .tit')?.innerText.trim();
                        }"""
IMAGES_READY = """() => [...document.querySelectorAll('.newcontbox img')]
                        .every(i => i.complete && i.naturalWidth > 0)"""
AT_BOTTOM = "window.scrollY + innerHeight >= document.querySelector('.newcontbox').getBoundingClientRect().bottom + scrollY"
TITLE = ".newstitle .tit"
BODY = ".newcontbox"
CONTAINER = ".newsCont"


def resolve_resource(url):
    """Exact HTTPS hosts and resource paths, no auth, custom ports or redirects."""
    try:
        parsed = urlsplit(url)
        if parsed.scheme == "http" and parsed.hostname in _IMAGE_HOSTS:
            # Upgrade legacy image references before any browser or Host I/O.
            url = "https:" + url[5:]
            parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
            or "\\" in url
            or any(ord(c) < 32 for c in url)
        ):
            return None
    except ValueError:
        return None
    host, path = parsed.hostname, parsed.path
    if not _allowed(host, path):
        return None
    return url, host == "cqnews.web.sdo.com" and path == "/api/news/newsDetail"


def _allowed(host, path):
    if host == "ff.web.sdo.com":
        return path.startswith("/web8/") and "%" not in path and ".." not in path
    if host == "cqnews.web.sdo.com":
        return path in ("/api/news/newsDetail", "/api/news/newsList")
    if host == "static.web.sdo.com":
        return path.startswith("/jijiamobile/pic/ff14/")
    # Official article illustrations and page chrome, not analytics scripts.
    if host in _IMAGE_HOSTS:
        return path.lower().endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"))
    return False


def detail_json(content, resource_url):
    """Unwrap an exact requested JSONP callback, without evaluating JavaScript.

    The official desktop client uses JSONP. The extracted JSON still has to
    pass the module's article identity/version validator before the original
    response can be fulfilled to that client.
    """
    query = parse_qs(
        urlsplit(resource_url).query,
        keep_blank_values=True,
        strict_parsing=True,
        max_num_fields=16,
    )
    callbacks = query.get("callback")
    if callbacks is None:
        return content
    if len(callbacks) != 1 or not re.fullmatch(
        r"[A-Za-z_$][A-Za-z0-9_$]{0,127}", callbacks[0]
    ):
        raise ValueError("official_page_jsonp_invalid")
    match = re.fullmatch(
        rb"\s*" + re.escape(callbacks[0].encode("ascii")) + rb"\s*\((.*)\)\s*;?\s*",
        content,
        flags=re.DOTALL,
    )
    if match is None:
        raise ValueError("official_page_jsonp_invalid")
    payload = match[1]
    # A greedy closing-parenthesis match must not hide trailing JavaScript
    # inside the candidate body. Require one complete JSON value here; the
    # module separately validates its article schema, identity and version.
    json.loads(payload)
    return payload


# Geometry only from the independently launched, allowlisted public page. Text
# line rectangles and images are protected; no CSS/layout/content is rewritten.
CONTENT_BOUNDARIES = r"""({y, height}) => {
    const root = document.querySelector('.newsCont');
    const boundaries = new Map();
    const protectedSpans = [];
    const add = (v, priority=0) => {
        v = Math.round(v - y);
        if (v > 0 && v < height)
            boundaries.set(v, Math.max(priority, boundaries.get(v) || 0));
    };
    const protect = rect => {
        if (!rect.width || !rect.height) return;
        const a = Math.max(0, Math.floor(rect.top + scrollY - y));
        const b = Math.min(height, Math.ceil(rect.bottom + scrollY - y));
        if (b > a) protectedSpans.push([a,b]);
    };
    for (const el of root.querySelectorAll('img,svg,canvas,video,iframe'))
        protect(el.getBoundingClientRect());
    for (const el of root.querySelectorAll('h1,h2,h3,h4,h5,h6,p,li,tr,section,div')) {
        const r = el.getBoundingClientRect();
        if (!r.width || !r.height) continue;
        const priority = /^H[1-6]$/.test(el.tagName) ? 2 : 1;
        add(r.top + scrollY, priority); add(r.bottom + scrollY);
    }
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    let node, count = 0;
    while (node = walker.nextNode()) {
        if (++count > 30000) throw Error('official_page_layout_budget');
        if (!node.textContent.trim()) continue;
        const range = document.createRange(); range.selectNodeContents(node);
        for (const r of range.getClientRects()) {
            protect(r); add(Math.floor(r.top + scrollY));
            add(Math.ceil(r.bottom + scrollY));
        }
    }
    if (boundaries.size > 30000 || protectedSpans.length > 30000)
        throw Error('official_page_layout_budget');
    return {boundaries: [...boundaries], protected: protectedSpans};
}"""
