"""Public X parser adapted from nyanshiba/muse-tan (MIT), commit 63a8ecb9f27744f6505d9bd49edf796dcf0e9e50.
Original OpenCode x-thread: nyanshiba; Python port and Article reconstruction: Museたん;
Article fallback: swizardlv. See LICENSE and UPSTREAM.md beside this file.
SameWindow supplies its own bounded HTTPS transport. No Muse CLI or file downloads.
"""

import html as htmlmod
import json
import re
import time
from urllib.parse import urlparse, parse_qs

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
CDN_HOST = "cdn.syndication.twimg.com"
MAX_HOPS = 12
PAGE_ATTEMPTS = 1
SYND_TIMEOUT = 10
PAGE_TIMEOUT = 20

STATUS_URL = re.compile(
    r"https?://(?:www\.|mobile\.|m\.)?(?:x|twitter)\.com/([^/]+)/status(?:es)?/(\d+)"
)
MIRROR_HOST = re.compile(r"^(?:api\.)?(?:fxtwitter|vxtwitter)\.com$")
REST_ID_RE = re.compile(r'\\?"rest_id\\?":\\?"(\d{19})\\?"')
CONVERSATION_RE = re.compile(r"conversationthread-(\d{19})")
FALLBACK_ID_RE = re.compile(r"\b2\d{18}\b")
TEXT_RE = re.compile(r'"text":"((?:[^"\\]|\\.)*)"')
EXPANDED_RE = re.compile(r'"expanded_url":"((?:[^"\\]|\\.)*)"[^{}]{0,240}?"url":"((?:[^"\\]|\\.)*)"')


def id_cmp_key(post_id: str):
    # Snowflake IDs exceed float/int53 safety in some languages. Python ints
    # are exact, but keep the original length-then-lexicographic rule so the
    # ordering matches the reference implementation bit for bit.
    return (len(post_id), post_id)


def status_target(url: str):
    """Return (author, start_id) for direct, mirror and oembed URLs."""
    m = STATUS_URL.search(url)
    if m:
        return m.group(1), m.group(2)
    try:
        u = urlparse(url)
    except ValueError:
        return None
    if u.hostname and MIRROR_HOST.match(u.hostname):
        m = re.match(r"^/([^/]+)/status(?:es)?/(\d+)", u.path)
        if m:
            return m.group(1), m.group(2)
        return None
    if u.hostname == "publish.twitter.com":
        inner = parse_qs(u.query).get("url", [None])[0]
        if inner:
            m = STATUS_URL.search(inner)
            if m:
                return m.group(1), m.group(2)
    if re.fullmatch(r"\d{5,25}", url.strip()):
        return None, url.strip()
    return None

# Transport is injected by the SameWindow worker; these are never opened here.
SYND_CLIENT = None
PAGE_CLIENT = None

def dlog(line: str) -> None:
    pass

class Syndication:
    def fetch(self, post_id: str):
        """Return the tweet JSON dict, {'__status': ...} for HTTP errors
        and for tombstones (with 'tombstone_text'), or None for
        transport/parse failures."""
        path = f"/tweet-result?id={post_id}&lang=en&token=0"
        try:
            status, _headers, body = SYND_CLIENT.get(
                path,
                headers={"user-agent": USER_AGENT, "accept": "application/json"},
            )
        except Exception:
            return None
        if status != 200:
            return {"__status": status}
        text = body.decode("utf-8", "replace")
        if len(text) <= 2:
            return {"__status": "empty"}
        try:
            data = json.loads(text)
        except Exception:
            return None
        if isinstance(data, dict) and data.get("__typename") == "TweetTombstone":
            inner = (data.get("tombstone") or {}).get("text") or {}
            return {"__status": "tombstone", "tombstone_text": inner.get("text")}
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("id_str"), str)
            or not data["id_str"].isdigit()
        ):
            return None
        return data


SYND = Syndication()


def classify_failure(j) -> dict:
    """Map a failed Syndication.fetch result to a machine-readable reason.

    The kinds name what was observed, not a guessed cause: an HTTP
    status, an empty body, a transport/parse failure, or a tombstone
    (the endpoint's own unavailable marker, whose text — when it
    carries one — is the endpoint's own statement of the reason).
    """
    if j is None:
        return {"kind": "transport_error"}
    status = j.get("__status")
    if isinstance(status, int):
        return {"kind": f"http_{status}", "status": status}
    if status == "tombstone":
        return {"kind": "tombstone", "detail": j.get("tombstone_text")}
    if status == "empty":
        return {"kind": "empty_response"}
    return {"kind": "transport_error"}


def failure_suffix(failure: dict) -> str:
    kind = failure.get("kind")
    if kind == "tombstone":
        detail = failure.get("detail")
        if detail:
            return f" (reason: tombstone — {detail})"
        return " (reason: tombstone — no reason given)"
    if kind and kind.startswith("http_"):
        return f" (reason: http {failure.get('status')})"
    if kind == "empty_response":
        return " (reason: empty response)"
    return " (reason: transport error)"


class Unavailable(Exception):
    """The start post could not be fetched; carries classify_failure()."""

    def __init__(self, failure):
        super().__init__("start post unavailable")
        self.failure = failure


def fetch_page(post_id: str, author: str) -> str:
    """Fetch the unauthenticated x.com status page HTML, or '' on failure."""
    path = f"/{author}/status/{post_id}"
    try:
        status, headers, body = PAGE_CLIENT.get(
            path,
            headers={
                "user-agent": USER_AGENT,
                "accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                "accept-language": "en",
            },
        )
    except Exception:
        return ""
    if status != 200:
        return ""
    ct = (headers.get("content-type") or "").lower()
    if ct and "html" not in ct:
        return ""
    return body.decode("utf-8", "replace")


# --- payload shaping ---------------------------------------------------------


def links_of(j) -> list:
    out = []
    entities = (j or {}).get("entities") or {}
    for e in list(entities.get("urls") or []) + list(entities.get("media") or []):
        if not isinstance(e, dict):
            continue
        expanded = e.get("expanded_url") or e.get("media_url_https")
        if e.get("url") and expanded:
            out.append({"tco": e["url"], "url": expanded})
    return out


def photos_of(j) -> list:
    """Photo attachments of a syndication payload, as download descriptors.

    Only type "photo" entries are returned. Videos and animated GIFs are
    dropped here, at the shaping boundary, so they never reach the media
    download or the output at all: videos and GIFs are not supported.
    """
    out = []
    for m in (j or {}).get("mediaDetails") or []:
        if not isinstance(m, dict) or m.get("type") != "photo":
            continue
        url = m.get("media_url_https")
        if not url:
            continue
        info = m.get("original_info") or {}
        out.append(
            {"url": url, "width": info.get("width"), "height": info.get("height")}
        )
    return out


def expand_links(text: str, links: list) -> str:
    out = text
    for link in sorted(links, key=lambda l: -len(l["tco"])):
        if link["tco"] in out:
            out = out.replace(link["tco"], link["url"])
    return out


def to_tweet(j) -> dict:
    quoted = (j or {}).get("quoted_tweet") or {}
    quotes = []
    if quoted.get("id_str"):
        quotes.append(
            {
                "id": str(quoted["id_str"]),
                "author": (quoted.get("user") or {}).get("screen_name") or "?",
                "favorite_count": quoted.get("favorite_count")
                if isinstance(quoted.get("favorite_count"), int)
                else None,
                "text": quoted.get("text") or "",
                "links": links_of(quoted),
                "media": photos_of(quoted),
            }
        )
    article = (j or {}).get("article") or {}
    return {
        "id": j["id_str"],
        "author": (j.get("user") or {}).get("screen_name") or "?",
        "created_at": j.get("created_at"),
        "favorite_count": j.get("favorite_count")
        if isinstance(j.get("favorite_count"), int)
        else None,
        "text": j.get("text") or "",
        "is_note": "note_tweet" in j,
        "is_article": bool(article),
        "article_title": article.get("title"),
        "article_preview": article.get("preview_text"),
        "full_text": None,
        "parent": j.get("in_reply_to_status_id_str") or None,
        "quotes": quotes,
        "links": links_of(j),
        "media": photos_of(j),
    }


def candidates_in(html: str, known: set, min_id: str) -> list:
    primary = REST_ID_RE.findall(html) + CONVERSATION_RE.findall(html)
    found = list(dict.fromkeys(primary))
    if found:
        return sorted(
            (c for c in found if id_cmp_key(c) > id_cmp_key(min_id) and c not in known),
            key=id_cmp_key,
        )
    return sorted(
        (
            c
            for c in dict.fromkeys(FALLBACK_ID_RE.findall(html))
            if id_cmp_key(c) > id_cmp_key(min_id) and c not in known
        ),
        key=id_cmp_key,
    )


# --- note full text ----------------------------------------------------------

_norm_re = re.compile(r"\s+")


def norm(s: str) -> str:
    return _norm_re.sub(" ", s).strip()


def json_str(raw: str):
    try:
        v = json.loads(f'"{raw}"')
        return v if isinstance(v, str) else None
    except Exception:
        return None


def decode_json_strings(html: str) -> list:
    unescaped = html.replace('\\"', '"').replace("\\\\", "\\")
    out = []
    for m in TEXT_RE.finditer(unescaped):
        v = json_str(m.group(1))
        if v is not None:
            out.append(v)
    return out


def note_key(text: str) -> str:
    normalized = norm(text)
    normalized = re.sub(r"\s*https?://t\.co/\w+\s*$", "", normalized, flags=re.I)
    normalized = re.sub(r"…\s*$", "", normalized).strip()
    return normalized[:120]


def note_full_text(html: str, truncated: str):
    texts = [t for t in decode_json_strings(html) if len(t) > len(truncated) + 20]
    if not texts:
        return None
    key = note_key(truncated)
    if not key:
        return None
    starts = [t for t in texts if norm(t).startswith(key)]
    if not starts:
        return None
    return max(starts, key=len)


def links_from_html(html: str) -> list:
    un = html.replace('\\"', '"').replace("\\\\", "\\")
    out, seen = [], set()
    for m in EXPANDED_RE.finditer(un):
        url = json_str(m.group(1))
        tco = json_str(m.group(2))
        if url is None or tco is None or not tco.startswith("https://t.co/"):
            continue
        if tco in seen:
            continue
        seen.add(tco)
        out.append({"tco": tco, "url": url})
    return out


# --- article full text (addition in this port, not in the original) -----------
# Article posts carry only a title and preview in the syndication payload.
# The page HTML embeds the article as Draft.js style content_state blocks,
# so the body can be rebuilt exactly, block by block, in order.


def _extract_json_array(text: str, start: int):
    """Return the JSON array starting at text[start] == '[', bracket matched
    with string awareness, or None."""
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        c = text[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c == "[":
            depth += 1
        elif c == "]":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start : i + 1])
                except Exception:
                    return None
    return None


def _tolerant_unescape(s: str) -> str:
    """Unescape one JSON-string layer, tolerating JS-only escapes (\\x3C
    and friends) that strict json.loads rejects: unknown escapes keep a
    literal backslash so the inner JSON still parses."""
    out = []
    simple = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
    i = 0
    while i < len(s):
        c = s[i]
        if c == "\\" and i + 1 < len(s):
            n = s[i + 1]
            if n in simple:
                out.append(simple[n])
                i += 2
                continue
            if n == "u":
                hp = s[i + 2 : i + 6]
                if len(hp) == 4 and all(ch in "0123456789abcdefABCDEF" for ch in hp):
                    out.append(chr(int(hp, 16)))
                    i += 6
                    continue
            out.append("\\\\")
            out.append(n)
            i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _article_blocks_escaped(page_html: str):
    """Fallback blocks extraction on the raw (still-escaped) page HTML.
    The naive unescape in article_full_text corrupts articles whose text
    carries JS-only escapes such as \\x3C, so bracket-match the array in
    escaped form (\\" toggles string state) and unescape tolerantly."""
    m = re.search(r'\\"blocks\\":\[', page_html)
    if not m:
        return None
    start = m.end() - 1
    depth = 0
    in_str = False
    i = start
    while i < len(page_html):
        c = page_html[i]
        if c == "\\":
            if i + 1 < len(page_html) and page_html[i + 1] == '"':
                in_str = not in_str
            i += 2
            continue
        if not in_str:
            if c == "[":
                depth += 1
            elif c == "]":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(_tolerant_unescape(page_html[start : i + 1]))
                    except Exception:
                        return None
        i += 1
    return None


def article_code_blocks(page_html: str) -> list:
    """Code blocks in an article render as x-article-code divs in the page
    HTML, outside content_state. Extract their plain text in order."""
    un = page_html.replace('\\"', '"').replace("\\\\", "\\")
    codes = []
    for m in re.finditer(r'class="x-article-code group', un):
        pre_start = un.find("<pre", m.start())
        if pre_start < 0:
            continue
        pre_end = un.find("</pre>", pre_start)
        if pre_end < 0:
            continue
        text = htmlmod.unescape(re.sub(r"<[^>]+>", "", un[pre_start:pre_end])).strip()
        if text and text not in codes:
            codes.append(text)
    return codes


def article_full_text(html: str, title, preview):
    un = html.replace('\\"', '"').replace("\\\\", "\\")
    idx = un.find('"content_state"')
    if idx < 0:
        return None
    bidx = un.find('"blocks":', idx)
    if bidx < 0:
        return None
    start = un.find("[", bidx)
    if start < 0:
        return None
    blocks = _extract_json_array(un, start)
    if not blocks:
        blocks = _article_blocks_escaped(html)
    if not blocks:
        return None
    parts = []  # ("text", str) or ("atomic", None) placeholders, in order
    for b in blocks:
        if not isinstance(b, dict):
            continue
        btype = b.get("type") or "unstyled"
        text = b.get("text") or ""
        if btype == "atomic":
            parts.append(("atomic", None))
            continue
        if not text.strip():
            continue
        parts.append(("text", f"## {text}" if btype.startswith("header") else text))
    texts = [v for kind, v in parts if kind == "text"]
    if not texts:
        return None
    if preview:
        plain = re.sub(r"^## ", "", "\n\n".join(texts), flags=re.M)
        if not norm(plain).startswith(norm(preview)[:40]):
            return None
    # Splice code blocks in. With exactly one, it belongs at the last
    # atomic block (the usual "paste this prompt" position). With several,
    # append them at the end in order rather than guess positions.
    codes = article_code_blocks(html)
    atomic_at = [i for i, (kind, _) in enumerate(parts) if kind == "atomic"]
    if len(codes) == 1 and atomic_at:
        parts[atomic_at[-1]] = ("text", f"```\n{codes[0]}\n```")
    elif codes:
        for code in codes:
            parts.append(("text", f"```\n{code}\n```"))
    body = "\n\n".join(v for kind, v in parts if kind == "text")
    if title and norm(title) not in norm(body):
        body = f"# {title}\n\n{body}"
    return body


# --- thread assembly ---------------------------------------------------------


class Thread:
    def __init__(self, start_id: str):
        self.start_id = start_id
        self.posts = []
        self.ancestors = []
        self.replies = []
        self.quoted = []
        self.excluded = 0
        self.start_page_ok = True
        self.uncompleted_longform = 0
        self.media_notes = []


def adopt(t: Thread, post: dict, known: set) -> bool:
    if post["author"] == t.posts[0]["author"]:
        if post["parent"] and any(p["id"] == post["parent"] for p in t.posts):
            t.posts.append(post)
            known.add(post["id"])
            return True
    elif post["parent"] and post["parent"] in known:
        t.replies.append(post)
        known.add(post["id"])
        return False
    t.excluded += 1
    known.add(post["id"])
    return False


def probe(t: Thread, ids: list, known: set) -> int:
    added = 0
    for post_id in ids:
        j = SYND.fetch(post_id)
        if not j or "__status" in j:
            t.excluded += 1
            known.add(post_id)
            continue
        if adopt(t, to_tweet(j), known):
            added += 1
    return added


def build(start_id: str) -> Thread:
    t0 = time.time()
    t = Thread(start_id)
    known = set()
    pages = {}

    def load_page(post_id: str, author: str) -> str:
        key = f"{author}/{post_id}"
        if key in pages:
            return pages[key]
        html = fetch_page(post_id, author)
        if html:
            pages[key] = html
        return html

    # Feature 1, up: walk to the root.
    cur = start_id
    while cur and cur not in known and len(t.posts) < 500:
        known.add(cur)
        j = SYND.fetch(cur)
        if not j or "__status" in j:
            t.excluded += 1
            if cur == start_id and not t.posts:
                raise Unavailable(classify_failure(j))
            break
        t.posts.append(to_tweet(j))
        cur = t.posts[-1]["parent"]
    if not t.posts:
        raise Unavailable({"kind": "transport_error"})
    t.posts.sort(key=lambda p: id_cmp_key(p["id"]))
    dlog(f"up-walk: start={start_id} posts={len(t.posts)} root={t.posts[0]['id']}")

    # Split other authors on the start path out of the body.
    root_author = t.posts[0]["author"]
    t.ancestors = [p for p in t.posts if p["author"] != root_author]
    if t.ancestors:
        t.posts = [p for p in t.posts if p["author"] == root_author]

    # The start page is fetched once here and reused below (down-walk seed,
    # reply enumeration and note completion all read from the same cache).
    start_post = next((p for p in t.posts if p["id"] == start_id), None) or next(
        (p for p in t.ancestors if p["id"] == start_id), None
    )
    start_html = ""
    if start_post:
        start_html = load_page(start_id, start_post["author"])
    t.start_page_ok = bool(start_html)

    # Feature 1, down: extend the author's self-chain to its end.
    for hop in range(MAX_HOPS):
        if not t.posts:
            break
        newest = max(t.posts, key=lambda p: id_cmp_key(p["id"]))["id"]
        cands = []
        for attempt in range(PAGE_ATTEMPTS):
            html = load_page(newest, t.posts[0]["author"])
            cands = candidates_in(html, known, newest)
            if cands:
                break
            if html:
                # Cached HTML cannot change between attempts. For the thin-page
                # specimen, fresh fetches at +5 s and +15 s also found no candidates.
                dlog(f"thin page for {newest} len={len(html)} attempt={attempt}, settling")
                break
            dlog(f"empty page for {newest} attempt={attempt}")
            time.sleep(1.5 * (attempt + 1))
        if not cands:
            break
        added = probe(t, cands, known)
        dlog(f"hop{hop}: cands={len(cands)} added={added}")
        if not added:
            break
    dlog(f"down-walk: posts={len(t.posts)} replies={len(t.replies)} excluded={t.excluded}")

    # Feature 2: replies visible on the start page.
    if start_html:
        extra = candidates_in(start_html, known, "0")
        if extra:
            probe(t, extra, known)

    # Feature 4: complete note tweets from their pages. Article posts take
    # the parallel path added in this port (title and preview only arrive
    # via syndication, the body lives in the page's content_state blocks).
    for p in t.posts:
        if p["is_article"]:
            page_html = load_page(p["id"], p["author"])
            full = article_full_text(page_html, p["article_title"], p["article_preview"])
            if full:
                p["full_text"] = full
                dlog(f"article completed: {p['id']} -> {len(full)} chars")
            else:
                t.uncompleted_longform += 1
            continue
        if not p["is_note"]:
            continue
        page_html = load_page(p["id"], p["author"])
        full = note_full_text(page_html, p["text"])
        if full and len(full) > len(p["text"]):
            p["full_text"] = full
            seen = {l["tco"] for l in p["links"]}
            for link in links_from_html(page_html):
                if link["tco"] not in seen:
                    p["links"].append(link)
            dlog(f"note completed: {p['id']} {len(p['text'])} -> {len(full)}")
        else:
            t.uncompleted_longform += 1

    t.posts.sort(key=lambda p: id_cmp_key(p["id"]))
    t.replies.sort(key=lambda p: id_cmp_key(p["id"]))

    # Feature 3: follow quotes until no new quote appears.
    post_ids = {p["id"] for p in t.posts}
    info = {}
    for p in t.posts:
        for q in p["quotes"]:
            info[q["id"]] = {"q": q, "quote_of": p["id"]}
    order = list(info.keys())
    done = set()
    i = 0
    while i < len(order):
        qid = order[i]
        i += 1
        if qid in done:
            continue
        done.add(qid)
        j = SYND.fetch(qid)
        if j and "__status" not in j:
            entry = info.get(qid)
            if entry:
                entry["q"]["author"] = (j.get("user") or {}).get("screen_name") or entry["q"]["author"]
                entry["q"]["text"] = j.get("text") or entry["q"]["text"]
                entry["q"]["links"] = links_of(j)
                entry["q"]["media"] = photos_of(j)
                if isinstance(j.get("favorite_count"), int):
                    entry["q"]["favorite_count"] = j["favorite_count"]
            qt = j.get("quoted_tweet") or {}
            if qt.get("id_str"):
                nid = str(qt["id_str"])
                if nid not in info:
                    info[nid] = {
                        "q": {
                            "id": nid,
                            "author": (qt.get("user") or {}).get("screen_name") or "?",
                            "favorite_count": qt.get("favorite_count")
                            if isinstance(qt.get("favorite_count"), int)
                            else None,
                            "text": qt.get("text") or "",
                            "links": links_of(qt),
                            "media": photos_of(qt),
                        },
                        "quote_of": qid,
                    }
                    order.append(nid)
    dlog(f"quoted walk: {len(info)} unique, {len(done)} refetched")
    for qid in order:
        if qid in post_ids or any(c["id"] == qid for c in t.quoted):
            continue
        entry = info.get(qid)
        if entry:
            t.quoted.append({**entry["q"], "quote_of": entry["quote_of"]})

    dlog(f"build total: ms={int((time.time() - t0) * 1000)}")
    return t


def _fav_suffix(p: dict) -> str:
    n = p.get("favorite_count")
    return f" · fav {n}" if isinstance(n, int) else ""


def _media_line(f: dict) -> str:
    dims = f"{f['width']}x{f['height']}" if f.get("width") and f.get("height") else ""
    return f"[media] photo {dims} -> {f['path']}".replace("  ", " ")


def post_text(p: dict) -> str:
    return expand_links(p.get("full_text") or p["text"], p["links"])


def render(t: Thread) -> str:
    head = (
        f"[x-thread] @{t.posts[0]['author']} / {len(t.posts)} posts / "
        f"root={t.posts[0]['id']} / start={t.start_id}"
    )
    lines = [head]
    for i, p in enumerate(t.posts):
        lines += ["", f"{i + 1}. {p['id']} · {p.get('created_at') or '?'}{_fav_suffix(p)}", post_text(p)]
        for f in p.get("media_files") or []:
            lines.append(_media_line(f))
    if t.quoted:
        lines += ["", f"[x-thread] quoted by the thread ({len(t.quoted)}):"]
        for q in t.quoted:
            lines.append(f"- {q['id']} · @{q['author']} · quoted by {q['quote_of']}{_fav_suffix(q)}")
            lines.append(f"  {expand_links(q['text'], q['links']).replace(chr(10), ' ')}")
            for f in q.get("media_files") or []:
                lines.append(f"  {_media_line(f)}")
    if t.ancestors:
        lines += [
            "",
            f"[x-thread] start path between the start post and the root, "
            f"by other authors ({len(t.ancestors)}):",
        ]
        for p in t.ancestors:
            lines.append(f"- {p['id']} · @{p['author']} · {p.get('created_at') or '?'}{_fav_suffix(p)} → {p['parent'] or '-'}")
            lines.append(f"  {post_text(p).replace(chr(10), ' ')}")
            for f in p.get("media_files") or []:
                lines.append(f"  {_media_line(f)}")
    if t.replies:
        lines += ["", f"[x-thread] replies by others ({len(t.replies)}):"]
        for p in t.replies:
            lines.append(f"- {p['id']} · @{p['author']} · {p.get('created_at') or '?'} → {p['parent']}")
            lines.append(f"  {post_text(p).replace(chr(10), ' ')}")
    notes = []
    if not t.start_page_ok:
        notes.append(
            "the start post's page could not be fetched, so the continuation, "
            "the replies and long-form completion may be missing. The posts "
            "above come from syndication and are complete as far as they go."
        )
    if t.uncompleted_longform:
        notes.append(
            f"{t.uncompleted_longform} long-form post(s) could not be completed "
            "from their pages, so their text may be truncated."
        )
    if t.replies:
        notes.append(
            "the reply list shows only what the public page exposes without a "
            "login, so its count is a floor, not a total."
        )
    notes += t.media_notes
    if notes:
        lines += ["", "[x-thread] notes:"]
        lines += [f"- {n}" for n in notes]
    return "\n".join(lines)


def to_json(t: Thread) -> dict:
    def shape(p, full=False, fav=True):
        d = {
            "id": p["id"],
            "author": p["author"],
            "created_at": p.get("created_at"),
            "text": post_text(p),
            "is_note": p["is_note"],
            "is_article": p.get("is_article", False),
            "article_title": p.get("article_title"),
            "note_completed": bool(p.get("full_text")),
            "parent": p["parent"],
            "url": f"https://x.com/{p['author']}/status/{p['id']}",
        }
        if fav and isinstance(p.get("favorite_count"), int):
            d["favorite_count"] = p["favorite_count"]
        if p.get("media_files"):
            d["media"] = p["media_files"]
        return d

    def _shape_quoted(q):
        d = {
            "id": q["id"],
            "author": q["author"],
            "text": expand_links(q["text"], q["links"]),
            "quote_of": q["quote_of"],
            "url": f"https://x.com/{q['author']}/status/{q['id']}",
        }
        if isinstance(q.get("favorite_count"), int):
            d["favorite_count"] = q["favorite_count"]
        if q.get("media_files"):
            d["media"] = q["media_files"]
        return d

    chain_ok = all(
        i == 0 or any(q["id"] == p["parent"] for q in t.posts)
        for i, p in enumerate(t.posts)
    )
    return {
        "start_id": t.start_id,
        "root_id": t.posts[0]["id"] if t.posts else None,
        "author": t.posts[0]["author"] if t.posts else None,
        "posts": [shape(p) for p in t.posts],
        "ancestors": [shape(p) for p in t.ancestors],
        "replies": [shape(p, fav=False) for p in t.replies],
        "quoted": [_shape_quoted(q) for q in t.quoted],
        "excluded": t.excluded,
        "diagnostics": {
            "chain_ok": chain_ok,
            "start_included": any(
                p["id"] == t.start_id for p in t.posts + t.ancestors + t.replies
            ),
            "notes_completed": sum(1 for p in t.posts if p.get("full_text")),
            "tco_remaining": len(re.findall(r"https://t\.co/\w+", render(t))),
            "start_page_ok": t.start_page_ok,
            "uncompleted_longform": t.uncompleted_longform,
        },
    }


