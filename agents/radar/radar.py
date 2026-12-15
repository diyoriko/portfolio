#!/usr/bin/env python3
"""Radar v4: a script collects candidates, the model only judges them.

    python3 -I agents/radar/radar.py            collect, judge, write radar-db.json, state.json, stats.json
    python3 -I agents/radar/radar.py --dry      collect and print, no model, nothing written
    python3 -I agents/radar/radar.py --no-write collect and judge, nothing written
    python3 -I agents/radar/radar.py --selftest

Runs once a day in GitHub Actions. Every find scored POST_MIN or more (AI news: NEWS_POST_MIN) goes to the Telegram channel the same day,
when RADAR_BOT_TOKEN is set. The owner's weekly run still picks at most three finds for "Попробовать" and does not post them again.
The model gets a numbered list and answers with numbers, so it cannot add a link that the script did not collect.
Exit 1 when fewer than 60% of the sources answered or the model gave no valid answer: the run is red and healthchecks.io gets no ping.
"""
import argparse
import concurrent.futures
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
DB, STATE, STATS = os.path.join(ROOT, "radar-db.json"), os.path.join(HERE, "state.json"), os.path.join(HERE, "stats.json")
MODEL, MAX_USD, MAX_TURNS, TIMEOUT_S = "claude-sonnet-5-5", "1.50", "12", 900
WINDOW_DAYS = 4          # a feed item is new for four days, so one failed run loses nothing; state.json drops repeats
KEEP_DAYS = 150          # how long state.json remembers what was shown
MAX_CANDIDATES = 60
MAX_PICKS = 4            # up to 3 work finds plus 1 AI product news
POST_MIN = 7             # finds scored this or more go to the channel on the day they are found (about one a day)
POST_SINCE = "2026-12-12"  # older finds are never posted: no burst of the backlog on the first run
POST_RETRY_DAYS = 3      # a find whose post failed is tried again by the next runs for this many days
CHANNEL = "@diyoriko_radar"
NEWS_TAG = "ai news"     # launches of AI products and models: judged on their own scale in prompt.md
NEWS_POST_MIN = 7        # news scored this or more go to the channel; tune it apart from POST_MIN
TAGS = {                 # tag: (English label, Russian label); new tags are added to _meta in radar-db.json for the site
    "figma×ai": ("Figma × AI", "Figma × AI"), "design + code": ("Design Engineering", "дизайн + код"), "skills": ("Skills & Plugins", "скиллы и плагины"),
    "tools": ("Tools", "инструменты"), "design systems": ("Design Systems", "дизайн-системы"), "process": ("Process", "процесс"),
    "a11y×ai": ("Accessibility × AI", "доступность × AI"), "motion×ai": ("Motion × AI", "анимация × AI"), "3d×ai": ("3D + AI", "3D + ИИ"),
    "brand×ai": ("brand × ai", "бренд × ИИ"), NEWS_TAG: ("AI News", "новости AI"), "kids×edtech": ("Kids & EdTech", "дети и EdTech"),
    "parents×retention": ("Parents & Retention", "родители и ретеншн"), "i18n×rtl": ("Localization & RTL", "локализация и RTL"),
    "react handoff": ("React Handoff", "handoff в React"), "design qa": ("Design QA", "дизайн-QA"),
}

FEEDS = {
    "figma-blog": "https://www.figma.com/blog/feed/atom.xml",
    "figma-releases": "https://www.figma.com/release-notes/feed/atom.xml",
    "claude-code": "https://github.com/anthropics/claude-code/releases.atom",
    "style-dictionary": "https://github.com/style-dictionary/style-dictionary/releases.atom",
    "tokens-studio": "https://github.com/tokens-studio/figma-plugin/releases.atom",
    "smashing": "https://www.smashingmagazine.com/feed/",
    "uxdesign": "https://uxdesign.cc/feed",
    "css-tricks": "https://css-tricks.com/feed/",
    "sidebar": "https://sidebar.io/feed.xml",
    "heydesigner": "https://heydesigner.com/feed/",
    "webflow": "https://webflow.com/updates/rss.xml",
    "motion-dev": "https://motion.dev/blog/rss.xml",
    "nngroup": "https://www.nngroup.com/feed/rss/",
    "codrops": "https://tympanus.net/codrops/feed/",
    "comeau": "https://www.joshwcomeau.com/rss.xml",
    "murphy-trueman": "https://blog.murphytrueman.com/feed",
    "automattic": "https://automattic.design/feed/",
    "webaim": "https://webaim.org/blog/feed",
    "chrome-dev": "https://developer.chrome.com/static/blog/feed.xml",
    "openai-news": "https://openai.com/news/rss.xml",
    "google-ai": "https://blog.google/technology/ai/rss/",
    "mui": "https://github.com/mui/material-ui/releases.atom",
    "playwright": "https://github.com/microsoft/playwright/releases.atom",
    "edsurge": "https://www.edsurge.com/articles_rss",
    "producthunt-design": "https://www.producthunt.com/feed?category=design-tools",
}
# Pages without a feed: a link that was not on the page before is a new post.
PAGES = {
    "framer": ("https://www.framer.com/updates/", r"/updates/[a-z0-9-]{4,}"),
    "lottiefiles": ("https://lottiefiles.com/blog", r"/blog/[a-z0-9-]+/[a-z0-9-]{8,}"),
    "design-patterns": ("https://smart-interface-design-patterns.com/articles/", r"/articles/[a-z0-9-]{6,}/?"),
    "claude-resources": ("https://claude.com/blog", r"/(?:blog|resources/articles)/[a-z0-9-]{6,}"),
    "supernova": ("https://www.supernova.io/blog", r"/blog/[a-z0-9-]{8,}"),
    "anthropic-news": ("https://www.anthropic.com/news", r"/news/[a-z0-9-]{6,}"),
}
GITHUB_QUERIES = [
    "claude skill design", "claude skill figma", "claude skill frontend", "agent skill ui", "claude code plugin",
    "figma mcp", "figma plugin ai", "design tokens", "design system ai", "animation skill", "accessibility agent",
    "edtech", "kids learning app", "gamification learning", "visual regression", "screenshot diff", "design review agent", "react i18n rtl",
]
GITHUB_DAYS, GITHUB_MIN_STARS = 120, 100
HN_QUERIES = ["figma", "design system", "claude skill", "claude code", "design tokens", "anthropic", "openai", "edtech", "onboarding"]
RELEVANT = re.compile(r"figma|design|\bux\b|\bui\b|front.?end|css|tailwind|shadcn|token|claude|cursor|\bmcp\b|prototyp|a11y|accessib|motion|animat|"
                      r"interface|component|storybook|typograph|\bskills?\b|agent|lottie|rive|framer|webflow|"
                      r"anthropic|openai|gemini|\bgpt|codex|child|\bkids?\b|parent|edtech|learn|lesson|gamif|retention|onboard|subscription|paywall|churn|"
                      r"i18n|locali[sz]|\brtl\b|\bmui\b|regression|screenshot|playwright", re.I)

SCHEMA = {"type": "object", "additionalProperties": False, "required": ["picks", "note"], "properties": {
    "note": {"type": "string", "maxLength": 300},
    "picks": {"type": "array", "maxItems": MAX_PICKS, "items": {
        "type": "object", "additionalProperties": False,
        "required": ["n", "title", "type", "tag", "desc_ru", "desc_en", "score"],
        "properties": {"n": {"type": "integer"}, "title": {"type": "string", "maxLength": 100},
                       "type": {"enum": ["article", "tool", "skill", "research", "talk"]},
                       "tag": {"enum": list(TAGS)},
                       "desc_ru": {"type": "string", "maxLength": 160}, "desc_en": {"type": "string", "maxLength": 160},
                       "score": {"type": "integer", "minimum": 1, "maximum": 10}}}}}}


def log(*a):
    print(datetime.now(timezone.utc).strftime("%H:%M:%S"), *a, flush=True)


def norm(u):
    """One link, one key: no scheme, www, tracking parameters, anchor or trailing slash."""
    p = urllib.parse.urlsplit((u or "").strip())
    q = [(k, v) for k, v in urllib.parse.parse_qsl(p.query) if not re.match(r"utm_|ref$|source$|fbclid|gclid", k)]
    host = re.sub(r"^www\.", "", (p.hostname or "").lower())
    return host + p.path.rstrip("/") + ("?" + urllib.parse.urlencode(q) if q else "")


def key(u):
    return hashlib.sha1(norm(u).lower().encode()).hexdigest()[:12]


def get(url, headers=None, timeout=25):
    h = {"User-Agent": "Mozilla/5.0 (compatible; radar/4)"}
    h.update(headers or {})
    for attempt in (1, 2):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
                return r.read(4_000_000).decode("utf-8", "replace")
        except (TimeoutError, ConnectionError):
            if attempt == 2:
                raise


def plain(t, n):
    t = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", html.unescape(t or "")))).strip()
    return t if len(t) <= n else t[:n].rsplit(" ", 1)[0] + "…"


def to_day(s):
    s = (s or "").strip()
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        pass
    try:
        return parsedate_to_datetime(s).date().isoformat()
    except (TypeError, ValueError):
        return re.match(r"\d{4}-\d\d-\d\d", s).group(0) if re.match(r"\d{4}-\d\d-\d\d", s) else ""


def parse_feed(xml):
    """RSS, RDF and Atom, by local tag names."""
    out = []
    root = ET.fromstring(re.sub(r"<!DOCTYPE[^>]*>", "", xml).encode("utf-8"))
    for e in root.iter():
        if e.tag.split("}")[-1] not in ("item", "entry"):
            continue
        f, link = {}, ""
        for c in e:
            t = c.tag.split("}")[-1]
            if t == "link" and not link:
                link = c.get("href") or (c.text or "")
            elif t == "link" and c.get("rel") == "alternate":
                link = c.get("href")
            elif t not in f:
                f[t] = "".join(c.itertext())
        out.append(dict(title=plain(f.get("title"), 140), url=link.strip(), day=to_day(f.get("published") or f.get("pubDate") or f.get("date") or f.get("updated")),
                        text=plain(f.get("description") or f.get("summary") or f.get("encoded") or f.get("content"), 260)))
    return out


def from_feed(name, url, since):
    return [dict(i, source=name) for i in parse_feed(get(url)) if i["url"].startswith("http") and i["day"] >= since]


def from_page(name, url, pattern, seen):
    """Links of the page that were never seen. The first visit only remembers them."""
    body, found = get(url), {}
    for m in re.finditer(r'<a\b[^>]*\bhref="([^"#?]+)[^"]*"[^>]*>(.*?)</a>', body, re.S):
        full = urllib.parse.urljoin(url, m.group(1))
        if urllib.parse.urlsplit(full).netloc == urllib.parse.urlsplit(url).netloc and re.fullmatch(pattern, urllib.parse.urlsplit(full).path):
            t = plain(m.group(2), 140)
            if len(t) > len(found.get(full, "")):
                found[full] = t
            found.setdefault(full, t)
    if len(found) < 3:
        raise ValueError(f"only {len(found)} links, the page changed")
    first = not any(v.get("s") == name for v in seen.values())
    slug = lambda u: u.rstrip("/").rsplit("/", 1)[-1].replace("-", " ")
    items = [dict(title=t or slug(u), url=u, day="", text="", source=name) for u, t in found.items()]
    if first:
        for i in items:
            seen[key(i["url"])] = dict(d=date.today().isoformat(), s=name)
        return []
    return items


def from_github(seen):
    h = {"Accept": "application/vnd.github+json"}
    if os.environ.get("GITHUB_TOKEN"):
        h["Authorization"] = "Bearer " + os.environ["GITHUB_TOKEN"]
    since, out, errors = (date.today() - timedelta(days=GITHUB_DAYS)).isoformat(), {}, 0
    for q in GITHUB_QUERIES:
        u = "https://api.github.com/search/repositories?sort=stars&order=desc&per_page=15&q=" + urllib.parse.quote(f"{q} in:name,description,topics created:>={since} stars:>={GITHUB_MIN_STARS}")
        try:
            rows = json.loads(get(u, h))["items"]
        except Exception as ex:
            errors += 1
            log("github", repr(q), type(ex).__name__)
            continue
        for r in rows:
            text = plain(r.get("description"), 260)
            if r["archived"] or r["fork"] or not RELEVANT.search(r["full_name"] + " " + text):
                continue
            age = max((date.today() - date.fromisoformat(r["created_at"][:10])).days, 1)
            out[r["html_url"]] = dict(title=r["full_name"], url=r["html_url"], day=r["created_at"][:10], text=text, source="github",
                                      stars=r["stargazers_count"], per_day=round(r["stargazers_count"] / age), license=(r.get("license") or {}).get("spdx_id"))
    if errors > len(GITHUB_QUERIES) / 2:
        raise RuntimeError(f"{errors} of {len(GITHUB_QUERIES)} searches failed")
    return list(out.values())


def from_hn():
    since, out = int((datetime.now(timezone.utc) - timedelta(days=WINDOW_DAYS)).timestamp()), {}
    for q in HN_QUERIES:
        u = "https://hn.algolia.com/api/v1/search?tags=story&hitsPerPage=20&query=" + urllib.parse.quote(q) + "&numericFilters=" + urllib.parse.quote(f"points>=40,created_at_i>={since}")
        for r in json.loads(get(u))["hits"]:
            if r.get("url"):
                out[r["url"]] = dict(title=plain(r["title"], 140), url=r["url"], day=r["created_at"][:10], text=f"{r['points']} points on Hacker News", source="hn")
    return list(out.values())


def is_new(c, seen, known):
    if norm(c["url"]).lower() in known:
        return False
    old = seen.get(key(c["url"]))
    # A repository comes back once its stars have tripled since the model last saw it.
    return old is None or (c.get("stars", 0) >= 3 * old.get("n", 10**9))


def collect(db, state):
    seen, known = state["seen"], {norm(i["url"]).lower() for i in db["items"] if i.get("url")}
    since = (date.today() - timedelta(days=WINDOW_DAYS)).isoformat()
    jobs = {n: (lambda n=n, u=u: from_feed(n, u, since)) for n, u in FEEDS.items()}
    jobs.update({n: (lambda n=n, v=v: from_page(n, v[0], v[1], seen)) for n, v in PAGES.items()})
    jobs.update({"github": lambda: from_github(seen), "hn": from_hn})
    got, failed = {}, {}
    with concurrent.futures.ThreadPoolExecutor(10) as ex:
        fut = {ex.submit(f): n for n, f in jobs.items()}
        for f in concurrent.futures.as_completed(fut):
            try:
                got[fut[f]] = f.result()
            except Exception as e:
                failed[fut[f]] = f"{type(e).__name__}: {str(e)[:80]}"
    strict = {"nngroup", "codrops", "css-tricks", "sidebar", "heydesigner", "hn", "producthunt-design", "chrome-dev", "comeau", "edsurge"}     # broad sources: only what touches the topic
    per, used = {}, set()
    for n in jobs:
        rows = []
        for c in sorted(got.get(n, []), key=lambda c: (-c.get("per_day", 0), c["day"]), reverse=False):
            if n in strict and not RELEVANT.search(c["title"] + " " + c["text"]):
                continue
            if is_new(c, seen, known) and norm(c["url"]).lower() not in used:
                used.add(norm(c["url"]).lower())
                rows.append(c)
        per[n] = rows
    # Round robin, so one loud source cannot take all the places.
    out, i = [], 0
    while len(out) < MAX_CANDIDATES and any(len(r) > i for r in per.values()):
        out += [r[i] for r in per.values() if len(r) > i]
        i += 1
    return out[:MAX_CANDIDATES], {n: len(r) for n, r in per.items()}, failed


def prompt_for(cands):
    rows = [json.dumps({k: v for k, v in dict(n=i, title=c["title"], url=c["url"], date=c["day"], source=c["source"], stars=c.get("stars"),
                                              stars_per_day=c.get("per_day"), text=c["text"]).items() if v not in (None, "")}, ensure_ascii=False)
            for i, c in enumerate(cands, 1)]
    return open(os.path.join(HERE, "prompt.md"), encoding="utf-8").read() + f"\n\nToday: {date.today().isoformat()}\n\n<candidates>\n" + "\n".join(rows) + "\n</candidates>\n"


def judge(cands):
    cmd = ["claude", "--print", "--model", MODEL, "--output-format", "json", "--json-schema", json.dumps(SCHEMA), "--max-budget-usd", MAX_USD,
           "--max-turns", MAX_TURNS, "--permission-mode", "dontAsk", "--tools", "WebFetch", "--allowedTools", "WebFetch",
           "--setting-sources", "", "--strict-mcp-config"]
    with tempfile.TemporaryDirectory() as cwd:
        env = {k: v for k, v in os.environ.items() if k not in ("GITHUB_TOKEN", "RADAR_BOT_TOKEN")}  # the model reads untrusted pages: no token near it
        r = subprocess.run(cmd, input=prompt_for(cands), capture_output=True, text=True, timeout=TIMEOUT_S, cwd=cwd, env=env)
    try:
        ans = json.loads(r.stdout)
    except ValueError:
        raise RuntimeError(f"the CLI gave no JSON, exit {r.returncode}")       # never its text: an API error can quote the token
    out = ans.get("structured_output")
    if ans.get("is_error") or not isinstance(out, dict):
        raise RuntimeError(f"no valid answer: {ans.get('subtype')}, {ans.get('num_turns')} turns")
    return out, dict(cost_usd=round(ans.get("total_cost_usd") or 0, 3), turns=ans.get("num_turns"), seconds=round((ans.get("duration_ms") or 0) / 1000))


def to_items(ans, cands):
    items, used = [], set()
    for p in ans["picks"]:
        if not 1 <= p["n"] <= len(cands) or p["n"] in used:
            log("dropped a pick with number", p["n"])
            continue
        used.add(p["n"])
        c, t = cands[p["n"] - 1], date.today().isoformat()
        it = dict(title=plain(p["title"], 100), url=c["url"], type=p["type"], tag=p["tag"], desc_ru=plain(p["desc_ru"], 160), desc_en=plain(p["desc_en"], 160),
                  date=c["day"] or t, priority=1 if p["score"] >= 8 else 2, score=p["score"], source=c["source"], added=t)
        if c.get("stars"):
            it["stars"] = c["stars"]
        items.append(it)
    return items


def save(path, d):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(d, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load(path, default):
    return json.load(open(path, encoding="utf-8")) if os.path.exists(path) else default


def remember(state, cands):
    t = date.today().isoformat()
    for c in cands:
        state["seen"][key(c["url"])] = {k: v for k, v in dict(d=t, s=c["source"], n=c.get("stars")).items() if v}
    cut = (date.today() - timedelta(days=KEEP_DAYS)).isoformat()
    # Links of a page without dates stay for good: an old link must not look new.
    state["seen"] = {k: v for k, v in state["seen"].items() if v["d"] >= cut or v.get("s") in PAGES}


def to_post(items):
    """Finds that go to the channel now: scored POST_MIN (news: NEWS_POST_MIN) or more, not posted yet, found in the last POST_RETRY_DAYS days."""
    cut = max(POST_SINCE, (date.today() - timedelta(days=POST_RETRY_DAYS)).isoformat())
    least = lambda i: NEWS_POST_MIN if i.get("tag") == NEWS_TAG else POST_MIN
    return [i for i in items if (i.get("score") or 0) >= least(i) and not i.get("posted") and i.get("source") and (i.get("added") or "") >= cut]


def channel_message(i):
    e = html.escape
    button = {"tool": "Try it", "skill": "View"}.get(i.get("type"), "Read")
    return dict(chat_id=CHANNEL, parse_mode="HTML", text=f"<b>{e(i['title'], quote=False)}</b>\n\n<blockquote>{e(i.get('desc_en', ''), quote=False)}</blockquote>",
                reply_markup=json.dumps({"inline_keyboard": [[{"text": button, "url": i["url"]}]]}))


def post(items, token):
    """Posts each find and marks it, so a failed post is tried again by the next run. Returns how many went out."""
    sent = 0
    for i in items:
        try:
            req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=urllib.parse.urlencode(channel_message(i)).encode())
            with urllib.request.urlopen(req, timeout=15) as r:
                ans = json.loads(r.read().decode("utf-8", "replace"))
        except Exception as ex:
            log("post failed:", type(ex).__name__)                     # never the exception text: it contains the URL with the token
            continue
        if ans.get("ok"):
            i["posted"], i["tg_message_id"], sent = date.today().isoformat(), ans["result"]["message_id"], sent + 1
    return sent


def selftest():
    assert norm("https://www.A.com/x/?utm_source=q&b=1#z") == "a.com/x?b=1"
    rss = '<rss><channel><item><title>A &amp;amp; B</title><link>https://a.com/1</link><pubDate>Tue, 01 Dec 2026 10:00:00 GMT</pubDate><description>&lt;p&gt;Hi&lt;/p&gt;</description></item></channel></rss>'
    assert parse_feed(rss) == [dict(title="A & B", url="https://a.com/1", day="2026-12-01", text="Hi")]
    atom = '<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>T</title><link rel="self" href="https://a.com/s"/><link rel="alternate" href="https://a.com/2"/><updated>2026-12-02T01:00:00Z</updated></entry></feed>'
    assert parse_feed(atom)[0]["url"] == "https://a.com/2" and parse_feed(atom)[0]["day"] == "2026-12-02"
    c = dict(url="https://github.com/a/b", stars=400, source="github", title="a/b", day="2026-12-01", text="")
    assert is_new(c, {}, set()) and not is_new(c, {}, {"github.com/a/b"})
    assert not is_new(c, {key(c["url"]): dict(d="x", n=200)}, set()) and is_new(c, {key(c["url"]): dict(d="x", n=100)}, set())
    pick = dict(n=1, title="B", type="tool", tag="tools", desc_ru="р", desc_en="e", score=8)
    got = to_items(dict(picks=[pick, pick, dict(pick, n=9)]), [c])
    assert len(got) == 1 and got[0]["url"] == c["url"] and got[0]["priority"] == 1
    t = date.today().isoformat()
    new = dict(got[0], added=max(t, POST_SINCE), score=7)
    assert to_post([new]) == [new] and not to_post([dict(new, score=6)]) and not to_post([dict(new, posted=t)])
    assert not to_post([dict(new, added="2026-12-01")]) and not to_post([dict(new, source=None)])
    news = dict(new, tag=NEWS_TAG, score=NEWS_POST_MIN)
    assert to_post([news]) == [news] and not to_post([dict(news, score=NEWS_POST_MIN - 1)])
    assert SCHEMA["properties"]["picks"]["items"]["properties"]["tag"]["enum"] == list(TAGS) and NEWS_TAG in TAGS
    assert all(RELEVANT.search(w) for w in ("Kids reading app", "Parent dashboard", "RTL layout", "Anthropic launches", "MUI v8"))
    assert "<b>B</b>" in channel_message(new)["text"] and "Try it" in channel_message(new)["reply_markup"]
    st = dict(seen={"old": dict(d="2020-01-01", s="github"), "page": dict(d="2020-01-01", s="framer")})
    remember(st, [c])
    assert set(st["seen"]) == {"page", key(c["url"])}
    print("selftest ok")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--no-write", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    db, state, stats = load(DB, None), load(STATE, {"seen": {}}), load(STATS, {"runs": []})
    cands, per, failed = collect(db, state)
    total = len(FEEDS) + len(PAGES) + 2
    log(f"{len(cands)} candidates from {total - len(failed)} of {total} sources", json.dumps({k: v for k, v in per.items() if v}))
    for n, e in failed.items():
        log("source failed:", n, e)
    if len(failed) > 0.4 * total:
        sys.exit("too many sources failed")
    if a.dry:
        for i, c in enumerate(cands, 1):
            print(i, c["source"], c["day"], c.get("stars", ""), c["title"][:90], c["url"])
        return None
    items, meta, note = [], {}, "no candidates"
    if cands:
        ans, meta = judge(cands)
        items, note = to_items(ans, cands), ans["note"]
    log(f"{len(items)} finds", json.dumps(meta))
    for i in items:
        log(" ", i["score"], i["tag"], i["title"], i["url"])
    if a.no_write:
        print(note)
        return None
    remember(state, cands)
    db["items"] = sorted(db["items"] + items, key=lambda x: x.get("date", ""), reverse=True)
    token = os.environ.get("RADAR_BOT_TOKEN", "").strip()
    queue = to_post(db["items"])
    if queue:
        log(f"posted {post(queue, token)} of {len(queue)}" if token else f"{len(queue)} to post, but RADAR_BOT_TOKEN is not set")
    stats["runs"] = (stats["runs"] + [dict(date=date.today().isoformat(), candidates=len(cands), finds=[i["source"] for i in items], per_source={k: v for k, v in per.items() if v},
                                           failed=sorted(failed), **meta)])[-120:]
    labels = db.setdefault("_meta", {}).setdefault("tags", {})
    for t, (en, ru) in TAGS.items():
        labels.setdefault(t, dict(en=en, ru=ru))
    save(DB, db)
    save(STATE, state)
    save(STATS, stats)
    return None


if __name__ == "__main__":
    main()
