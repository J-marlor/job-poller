#!/usr/bin/env python3
"""Job poller: watches employer job boards and USAJOBS for new entry-level IT
postings in your areas and pushes each new match to your phone with ntfy.

Runs on GitHub Actions (see .github/workflows/poll.yml). Everything it needs to
know lives in config.yaml; state is kept in data/ and committed back each run.

Usage:
  python poller.py              # normal run (alerts + saves state)
  python poller.py --dry-run    # print matches only; no alerts, nothing saved
  python poller.py --only usaa  # run only sources whose name contains "usaa"
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sys
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlparse, urlunparse

import requests
import yaml

ROOT = Path(__file__).resolve().parent
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36 personal-job-poller/1.0"
TIMEOUT = 25


class SkipSource(Exception):
    """Source deliberately skipped (e.g. missing API key)."""


# ----------------------------------------------------------------- helpers
def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(d: dt.datetime) -> str:
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


def norm(s: str | None) -> str:
    return " ".join((s or "").split())


def sha(*parts: str) -> str:
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:16]


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n")
    tmp.replace(path)


def days_ago_from_label(label: str | None) -> int | None:
    """Workday 'postedOn' labels: 'Posted Today', 'Posted Yesterday', 'Posted 3 Days Ago', 'Posted 30+ Days Ago'."""
    if not label:
        return None
    s = label.lower()
    if "today" in s:
        return 0
    if "yesterday" in s:
        return 1
    m = re.search(r"(\d+)\+?\s*day", s)
    return int(m.group(1)) if m else None


# ----------------------------------------------------------------- HTTP
class Http:
    """requests wrapper: retries, timeouts and a polite per-host delay."""

    def __init__(self, delay: float = 1.0, session: requests.Session | None = None):
        self.s = session or requests.Session()
        self.s.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
        self.delay = delay
        self._last: dict[str, float] = {}

    def _wait(self, url: str) -> None:
        host = urlparse(url).netloc
        gap = time.monotonic() - self._last.get(host, 0)
        if gap < self.delay:
            time.sleep(self.delay - gap)
        self._last[host] = time.monotonic()

    def request(self, method: str, url: str, **kw) -> requests.Response:
        kw.setdefault("timeout", TIMEOUT)
        last_err: Exception | None = None
        for attempt in range(3):
            self._wait(url)
            try:
                r = self.s.request(method, url, **kw)
                if r.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                    time.sleep(3 * (attempt + 1))
                    continue
                r.raise_for_status()
                return r
            except requests.RequestException as e:
                last_err = e
                status = getattr(getattr(e, "response", None), "status_code", None)
                if status and status < 500 and status != 429:
                    break  # 4xx: retrying won't help
                time.sleep(3 * (attempt + 1))
        raise last_err  # type: ignore[misc]

    def get(self, url, **kw):
        return self.request("GET", url, **kw)

    def post(self, url, **kw):
        return self.request("POST", url, **kw)


# ----------------------------------------------------------------- matching
STATE_WORDS = {"co": "co|colorado", "ny": "ny|new york", "tx": "tx|texas", "mt": "mt|montana"}


def _expand(pattern: str) -> str:
    """'westminster@co' -> westminster near 'co'/'colorado' (either order)."""
    if "@" not in pattern:
        return pattern
    city, st = pattern.rsplit("@", 1)
    states = STATE_WORDS.get(st.strip().lower(), re.escape(st))
    return rf"{city}.{{0,25}}\b({states})\b|\b({states})\b.{{0,25}}{city}"


class Matcher:
    def __init__(self, cfg: dict):
        t = cfg["titles"]
        self.categories = [
            (name, [re.compile(p, re.I) for p in pats]) for name, pats in t["include"].items()
        ]
        self.exclude = [re.compile(p, re.I) for p in t.get("exclude", [])]
        # Software titles are skipped everywhere except sources marked `software: true`
        # (clearable defense contractors), where entry-level ones match the "software" category.
        self.software_exclude = [re.compile(p, re.I) for p in t.get("software_exclude", [])]
        self.software_include = [re.compile(p, re.I) for p in t.get("software_include", [])]
        self.level2 = re.compile(t.get("level2", r"$^"), re.I)
        self.level2_ok = set(t.get("level2_allowed_in", ["helpdesk"]))
        self.areas = []
        for code, a in cfg["areas"].items():
            self.areas.append((code, [re.compile(_expand(p), re.I) for p in a["match"]]))
        self.area_cfg = cfg["areas"]
        self.include_denver = cfg.get("settings", {}).get("include_denver", True)
        rem = cfg["areas"].get("remote", {})
        self.remote_ok = re.compile(rem.get("ok_if", r"$^"), re.I)
        self.remote_filler = re.compile(rem.get("filler", r"$^"), re.I)

    def _remote_allowed(self, loc: str) -> bool:
        """Remote counts only if it's U.S.-wide/one of his states, or names no other place."""
        if self.remote_ok.search(loc):
            return True
        rest = re.sub(r"[^a-z ]", " ", self.remote_filler.sub(" ", loc))
        return not rest.strip()

    @staticmethod
    def _clean_title(title: str) -> str:
        t = norm(title).lower()
        # "Technician I/II", "Analyst I or II", "I-II" -> treat as level I
        t = re.sub(r"\bi\s*(/|-|or)\s*ii\b", "i", t)
        return t

    def category(self, title: str, software: bool = False) -> str | None:
        t = self._clean_title(title)
        if any(p.search(t) for p in self.exclude):
            return None
        is_software = any(p.search(t) for p in self.software_exclude)
        if is_software and not software:
            return None
        for name, pats in self.categories:
            if any(p.search(t) for p in pats):
                if self.level2.search(t) and name not in self.level2_ok:
                    return None
                return name
        if software and any(p.search(t) for p in self.software_include):
            if self.level2.search(t):
                return None
            return "software"
        return None

    def area(self, location: str, remote: bool = False) -> str | None:
        loc = norm(re.sub(r"[_:|/\\]+", " ", location or "")).lower()
        for code, pats in self.areas:
            if code == "remote" and (remote or any(p.search(loc) for p in pats)):
                if self._remote_allowed(loc):
                    return "remote"
                continue
            if any(p.search(loc) for p in pats):
                if code == "den" and not self.include_denver:
                    return None
                return code
        return None


# ----------------------------------------------------------------- source types
def detect_type(src: dict) -> str:
    if src.get("type"):
        return src["type"]
    host = urlparse(src.get("url", "")).netloc.lower()
    if "myworkdayjobs.com" in host or "myworkdaysite.com" in host:
        return "workday"
    if "greenhouse.io" in host:
        return "greenhouse"
    if "lever.co" in host:
        return "lever"
    if "smartrecruiters.com" in host:
        return "smartrecruiters"
    return "page"


def _path_parts(url: str) -> list[str]:
    parts = [p for p in urlparse(url).path.split("/") if p]
    return [p for p in parts if not re.fullmatch(r"[a-z]{2}-[A-Z]{2}", p)]  # drop locale like en-US


def workday_endpoints(url: str) -> tuple[str, str]:
    """Return (api_base, public_base) for a Workday career-site URL."""
    u = urlparse(url)
    host = u.netloc
    parts = _path_parts(url)
    if "myworkdaysite.com" in host:
        i = parts.index("recruiting")
        tenant, site = parts[i + 1], parts[i + 2]
        public = f"https://{host}/recruiting/{tenant}/{site}"
    else:
        tenant, site = host.split(".")[0], parts[0]
        public = f"https://{host}/{site}"
    return f"https://{host}/wday/cxs/{tenant}/{site}", public


def workday_api_candidates(url: str) -> list[tuple[str, str]]:
    """(api_base, referer) pairs to try: wdN.myworkdaysite.com first, then the URL's own host."""
    host = urlparse(url).netloc
    api, public = workday_endpoints(url)
    if "myworkdaysite.com" in host:
        return [(api, public)]
    tenant, wd = host.split(".")[0], host.split(".")[1]
    site = api.rsplit("/", 1)[1]
    alt = f"https://{wd}.myworkdaysite.com"
    return [(f"{alt}/wday/cxs/{tenant}/{site}", f"{alt}/recruiting/{tenant}/{site}"), (api, public)]


def fetch_workday(http: Http, src: dict, matcher: Matcher, cfg: dict) -> list[dict]:
    api, public = workday_endpoints(src["url"])
    searches = src.get("search") or [""]
    max_pages = int(src.get("max_pages", 10 if searches == [""] else 3))
    # Workday's myworkdayjobs.com front door rate-limits cloud servers (HTTP 429), while the
    # same API on wdN.myworkdaysite.com answers. Try that first, then the usual address.
    first_body = {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": searches[0]}
    api, headers, first, errs = None, {}, None, []
    for cand_api, referer in workday_api_candidates(src["url"]):
        h = {"Accept": "application/json", "Content-Type": "application/json",
             "Origin": f"https://{urlparse(cand_api).netloc}", "Referer": referer}
        try:
            first = http.post(f"{cand_api}/jobs", json=first_body, headers=h).json()
            api, headers = cand_api, h
            break
        except requests.RequestException as e:
            code = getattr(getattr(e, "response", None), "status_code", None)
            errs.append(f"{urlparse(cand_api).netloc}: {code or type(e).__name__}")
    if api is None:
        # e.g. "wd1.myworkdaysite.com: 404; x.wd1.myworkdayjobs.com: 429" -> 404 means the board address is wrong
        raise requests.RequestException("; ".join(errs))
    src["_diag"] = f"via {urlparse(api).netloc}; {first.get('total', '?')} jobs on board"
    seen, out = set(), []
    for term in searches:
        total = None
        for page in range(max_pages):
            body = {"appliedFacets": {}, "limit": 20, "offset": page * 20, "searchText": term}
            if first is not None and term == searches[0] and page == 0:
                data, first = first, None
            else:
                data = http.post(f"{api}/jobs", json=body, headers=headers).json()
            if total is None:
                total = data.get("total") or 0
            posts = data.get("jobPostings") or []
            if not posts:
                break
            for p in posts:
                path = p.get("externalPath") or ""
                if not path or path in seen:
                    continue
                seen.add(path)
                title = p.get("title") or ""
                location = p.get("locationsText") or ""
                remote = "remote" in (p.get("remoteType") or "").lower()
                # Multi-location jobs only say "3 Locations": look up the detail, but only for title matches.
                if re.fullmatch(r"\d+\s+locations?", location.strip(), re.I) and matcher.category(title, bool(src.get("software"))):
                    try:
                        info = http.get(f"{api}{path}", headers=headers).json().get("jobPostingInfo", {})
                        locs = [info.get("location") or ""] + list(info.get("additionalLocations") or [])
                        location = "; ".join(x for x in locs if x) or location
                        remote = remote or "remote" in (info.get("remoteType") or "").lower()
                    except Exception:
                        pass
                ago = days_ago_from_label(p.get("postedOn"))
                req = re.search(r"_([A-Za-z0-9-]+)$", path)
                out.append({
                    "uid": f"wd:{api.split('/cxs/')[1]}:{req.group(1) if req else path}",
                    "title": title,
                    "location": location,
                    "remote": remote,
                    "url": public + path,
                    "posted_days_ago": ago,
                    "posted_label": p.get("postedOn") or "",
                })
            if (page + 1) * 20 >= total:
                break
            if all((days_ago_from_label(p.get("postedOn")) or 0) >= 30 for p in posts):
                break  # rest of the list is older than 30 days
    return out


def fetch_greenhouse(http: Http, src: dict, matcher: Matcher, cfg: dict) -> list[dict]:
    token = _path_parts(src["url"])[0]
    data = http.get(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs").json()
    out = []
    for j in data.get("jobs", []):
        posted = (j.get("first_published") or "")[:10] or None
        out.append({
            "uid": f"gh:{token}:{j['id']}",
            "title": j.get("title", ""),
            "location": (j.get("location") or {}).get("name", ""),
            "remote": False,
            "url": j.get("absolute_url", ""),
            "posted": posted,
            "posted_label": f"Posted {posted}" if posted else "",
        })
    return out


def fetch_lever(http: Http, src: dict, matcher: Matcher, cfg: dict) -> list[dict]:
    company = _path_parts(src["url"])[0]
    data = http.get(f"https://api.lever.co/v0/postings/{company}", params={"mode": "json"}).json()
    out = []
    for j in data:
        cats = j.get("categories") or {}
        created = j.get("createdAt")
        posted = dt.datetime.fromtimestamp(created / 1000, dt.timezone.utc).strftime("%Y-%m-%d") if created else None
        locs = [cats.get("location") or ""] + list(cats.get("allLocations") or [])
        out.append({
            "uid": f"lv:{company}:{j['id']}",
            "title": j.get("text", ""),
            "location": "; ".join(dict.fromkeys(x for x in locs if x)),
            "remote": (j.get("workplaceType") or "").lower() == "remote",
            "url": j.get("hostedUrl", ""),
            "posted": posted,
            "posted_label": f"Posted {posted}" if posted else "",
        })
    return out


def fetch_smartrecruiters(http: Http, src: dict, matcher: Matcher, cfg: dict) -> list[dict]:
    company = _path_parts(src["url"])[0]
    out, offset = [], 0
    for _ in range(int(src.get("max_pages", 5))):
        data = http.get(
            f"https://api.smartrecruiters.com/v1/companies/{company}/postings",
            params={"limit": 100, "offset": offset},
        ).json()
        for j in data.get("content", []):
            loc = j.get("location") or {}
            place = loc.get("fullLocation") or ", ".join(x for x in (loc.get("city"), loc.get("region")) if x)
            posted = (j.get("releasedDate") or "")[:10] or None
            out.append({
                "uid": f"sr:{company}:{j['id']}",
                "title": j.get("name", ""),
                "location": place,
                "remote": bool(loc.get("remote")),
                "url": f"https://jobs.smartrecruiters.com/{company}/{j['id']}",
                "posted": posted,
                "posted_label": f"Posted {posted}" if posted else "",
            })
        offset += 100
        src["_diag"] = f"{data.get('totalFound', '?')} jobs on board"
        if offset >= (data.get("totalFound") or 0):
            break
    return out


def fetch_usajobs(http: Http, src: dict, matcher: Matcher, cfg: dict) -> list[dict]:
    key, email = os.environ.get("USAJOBS_API_KEY"), os.environ.get("USAJOBS_EMAIL")
    if not key or not email:
        raise SkipSource("no USAJOBS_API_KEY / USAJOBS_EMAIL secret yet")
    settings = cfg.get("settings", {})
    params = {**settings.get("usajobs_defaults", {}), **(src.get("params") or {})}
    headers = {"Host": "data.usajobs.gov", "User-Agent": email, "Authorization-Key": key}
    data = http.get("https://data.usajobs.gov/api/search", params=params, headers=headers).json()
    max_grade = int(settings.get("usajobs_max_low_grade", 7))
    out = []
    for item in (data.get("SearchResult") or {}).get("SearchResultItems", []):
        d = item.get("MatchedObjectDescriptor") or {}
        details = ((d.get("UserArea") or {}).get("Details") or {})
        plan = ((d.get("JobGrade") or [{}])[0] or {}).get("Code", "")
        low, high = details.get("LowGrade") or "", details.get("HighGrade") or ""
        if plan in ("GS", "GG", "GL") and low.isdigit() and int(low) > max_grade:
            continue  # GS-9 and up need specialized experience
        grade = f"{plan}-{int(low)}" + (f"/{int(high)}" if high.isdigit() and high != low else "") if low.isdigit() else plan
        posted = (d.get("PublicationStartDate") or "")[:10] or None
        closes = (d.get("ApplicationCloseDate") or "")[:10]
        out.append({
            "uid": f"usajobs:{item.get('MatchedObjectId') or d.get('PositionID')}",
            "title": d.get("PositionTitle", ""),
            "employer": d.get("OrganizationName") or d.get("DepartmentName") or "Federal",
            "location": d.get("PositionLocationDisplay") or "; ".join(
                (p or {}).get("LocationName", "") for p in (d.get("PositionLocation") or [])),
            "remote": False,
            "url": d.get("PositionURI", ""),
            "posted": posted,
            "posted_label": f"Opened {posted}" + (f", closes {closes}" if closes else ""),
            "extra": f"{grade}" + (f" · {', '.join(details.get('HiringPath') or [])}" if details.get("HiringPath") else ""),
        })
    return out


class _PageScan(HTMLParser):
    INLINE = {"a", "b", "strong", "em", "i", "u", "font", "small", "abbr"}
    SKIP = {"script", "style", "noscript", "svg", "head"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self.texts: list[str] = []
        self.frames: list[str] = []
        self._a: list | None = None
        self._buf: list[str] = []
        self._skip = 0

    def _flush(self):
        t = norm(" ".join(self._buf))
        if t:
            self.texts.append(t)
        self._buf = []

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip += 1
        if tag == "a":
            self._a = [dict(attrs).get("href") or "", []]
        if tag in ("iframe", "frame") and dict(attrs).get("src"):
            self.frames.append(dict(attrs)["src"])
        if tag not in self.INLINE:
            self._flush()

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip:
            self._skip -= 1
        if tag == "a" and self._a is not None:
            text = norm(" ".join(self._a[1]))
            if text:
                self.links.append((self._a[0], text))
            self._a = None
        if tag not in self.INLINE:
            self._flush()

    def handle_data(self, data):
        if self._skip:
            return
        if self._a is not None:
            self._a[1].append(data)
        self._buf.append(data)


def _scan(http: Http, url: str, headers: dict, unescape_js: bool = False):
    r = http.get(url, headers=headers)
    text = r.text
    if unescape_js:  # boards that write their list with JavaScript strings
        text = text.replace('\\"', '"').replace("\\'", "'").replace("\\/", "/")
    scan = _PageScan()
    scan.feed(text)
    scan.close()
    return r, scan


def fetch_page(http: Http, src: dict, matcher: Matcher, cfg: dict) -> list[dict]:
    """Generic board page: job titles that are links (or plain text lines) matching your title rules."""
    headers = src.get("headers") or {}
    pat = re.compile(src["link_pattern"], re.I) if src.get("link_pattern") else None
    debug = bool(os.environ.get("POLLER_DEBUG"))
    diags, chosen, last_err = [], None, None
    for url in src.get("urls") or [src["url"]]:
        try:
            r, scan = _scan(http, url, headers, bool(src.get("unescape_js")))
        except requests.RequestException as e:
            last_err = e
            diags.append(f"{url}: {type(e).__name__} {str(e)[:80]}")
            continue
        if debug:
            print(f"  DEBUG {url} -> HTTP {r.status_code}, {len(r.text)} bytes")
            for h, t in scan.links[:80]:
                print(f"    link: {h[:110]} | {t[:60]}")
            print(f"    frames: {scan.frames[:10]}")
            refs = re.findall(r"[\w./?=&%:-]*(?:jobpostings|Output\.asp|AppliTrackJobId|/jobs/\d+|rss)[\w./?=&%:-]*", r.text, re.I)
            print(f"    refs: {list(dict.fromkeys(refs))[:20]}")
        # Follow same-site frames (some boards load the list in an iframe).
        for f in [urljoin(url, f) for f in scan.frames][:2]:
            if urlparse(f).netloc != urlparse(url).netloc or not src.get("follow_frames", True):
                continue
            try:
                _, s2 = _scan(http, f, headers)
                scan.links += [(urljoin(f, h), t) for h, t in s2.links]
                scan.texts += s2.texts
                diags.append(f"followed frame {f}")
            except requests.RequestException:
                pass
        pat_links = [t for h, t in scan.links if pat and pat.search(h)]
        diags.append(f"{url[:70]}: HTTP {r.status_code}, {len(r.text) // 1024} KB, {len(scan.links)} links, "
                     f"{len(scan.texts)} text lines"
                     + (f", {len(pat_links)} job links (e.g. {', '.join(pat_links[:3])})" if pat else ""))
        chosen = (url, scan)
        if pat is None or pat_links:
            break
    if chosen is None:
        raise last_err  # type: ignore[misc]
    url, scan = chosen
    sample = " | ".join(t for t in scan.texts if 6 < len(t) < 80)[:250]
    src["_diag"] = "; ".join(diags) + f"; sample: {sample}"
    base = src.get("link_base") or url
    board = src.get("board_url") or url
    out, seen_titles = [], set()
    # `title_cut`: regexes removed from link text (e.g. a trailing "Centennial, CO  Category  12/04/2026")
    cuts = [re.compile(c, re.I) for c in (src.get("title_cut") or [])]
    for href, text in scan.links:
        for c in cuts:
            text = c.sub("", text).strip()
        if not (4 <= len(text) <= 140):
            continue
        if pat and not pat.search(href):
            continue
        if not matcher.category(text, bool(src.get("software"))):
            continue
        real_link = href and not href.lower().startswith(("javascript:", "mailto:", "#"))
        absu = urljoin(base, href) if real_link else board
        clean = urlunparse(urlparse(absu)._replace(fragment=""))
        seen_titles.add(text.lower())
        # iCIMS lists read "Title Network Engineer" / "External Job Posting Title ..."; drop the label
        # from the title shown (the uid keeps the raw text so already-seen jobs don't re-alert).
        shown = re.sub(r"^(external job posting )?title\s+", "", text, flags=re.I)
        out.append({"uid": f"pg:{sha(clean, text)}", "title": shown, "location": "", "remote": False,
                    "url": clean, "posted_label": ""})
    if not pat and src.get("text_lines", True):
        for text in scan.texts:
            if not (4 <= len(text) <= 120) or text.lower() in seen_titles:
                continue
            if not matcher.category(text, bool(src.get("software"))):
                continue
            seen_titles.add(text.lower())
            out.append({"uid": f"pg:{sha(src['name'], text.lower())}", "title": text, "location": "",
                        "remote": False, "url": board, "posted_label": ""})
    return out


def fetch_applitrack(http: Http, src: dict, matcher: Matcher, cfg: dict) -> list[dict]:
    """Frontline/AppliTrack school-district boards: config needs only `client` (e.g. d49).
    The list page shows each posting's title as text followed by 'JobID: 12345' and 'Date Posted: m/d/yyyy'."""
    base = f"https://www.applitrack.com/{src['client']}/onlineapp/"
    board = base + "default.aspx?all=1"
    r, scan = _scan(http, base + "jobpostings/Output.asp?all=1", {}, unescape_js=True)
    texts = scan.texts
    if os.environ.get("POLLER_DEBUG"):
        i = next((k for k, t in enumerate(texts) if "jobid" in t.lower()), 0)
        print("  DEBUG text lines around the first JobID:")
        for t in texts[max(0, i - 12):i + 20]:
            print(f"    | {t[:100]}")
    n_open = re.search(r"\(\s*(\d+) openings?\)", " ".join(texts[:40]))
    src["_diag"] = f"HTTP {r.status_code}, {len(r.text) // 1024} KB, {n_open.group(1) if n_open else '?'} openings listed"
    out, seen = [], set()
    for i, t in enumerate(texts):
        if not (4 <= len(t) <= 120) or not matcher.category(t):
            continue
        window = " ".join(texts[i + 1:i + 16])
        # The JobID line comes right after the title; requiring that keeps description text from matching.
        jid = re.search(r"JobID:?\s*(\d+)", " ".join(texts[i + 1:i + 3]), re.I)
        if not jid or jid.group(1) in seen:
            continue
        seen.add(jid.group(1))
        posted = None
        d = re.search(r"Date Posted:?\s*(\d{1,2})/(\d{1,2})/(\d{4})", window, re.I)
        if d:
            posted = f"{d.group(3)}-{int(d.group(1)):02d}-{int(d.group(2)):02d}"
        out.append({
            "uid": f"at:{src['client'].lower()}:{jid.group(1)}",
            "title": t,
            "location": "",
            "remote": False,
            "url": f"{base}default.aspx?AppliTrackJobID={jid.group(1)}&AppliTrackLayoutMode=detail&AppliTrackViewPosting=1",
            "posted": posted,
            "posted_label": f"Posted {posted}" if posted else "",
        })
    return out


def fetch_taleo(http: Http, src: dict, matcher: Matcher, cfg: dict) -> list[dict]:
    """Oracle Taleo Enterprise career sections (e.g. CU Careers). Config: host, section, portal, optional location id."""
    host, section, portal = src["host"], str(src.get("section", "2")), src["portal"]
    api = f"https://{host}/careersection/rest/jobboard/searchjobs?lang=en&portal={portal}"
    headers = {"Content-Type": "application/json", "Accept": "application/json", "X-Requested-With": "XMLHttpRequest",
               "tz": "GMT-07:00", "tzname": "America/Denver",
               "Referer": f"https://{host}/careersection/{section}/jobsearch.ftl?lang=en&portal={portal}"}
    sel = lambda ids: {"searchFilterSelections": [{"id": i, "selectedValues": []} for i in ids]}
    out, total = [], None
    for page in range(1, int(src.get("max_pages", 8)) + 1):
        body = {"multilineEnabled": False,
                "sortingSelection": {"sortBySelectionParam": "3", "ascendingSortingOrder": "false"},
                "fieldData": {"fields": {"KEYWORD": src.get("keyword", ""), "LOCATION": str(src.get("location", "")),
                                         "ORGANIZATION": ""}, "valid": True},
                "filterSelectionParam": sel(["POSTING_DATE", "LOCATION", "JOB_FIELD"]),
                "advancedSearchFiltersSelectionParam": sel(["ORGANIZATION", "LOCATION", "JOB_FIELD", "JOB_NUMBER",
                                                            "URGENT_JOB", "EMPLOYEE_STATUS", "STUDY_LEVEL",
                                                            "WILL_TRAVEL", "JOB_SHIFT"]),
                "pageNo": page}
        data = http.post(api, json=body, headers=headers).json()
        reqs = data.get("requisitionList") or []
        if total is None:
            total = (data.get("pagingData") or {}).get("totalCount")
            if os.environ.get("POLLER_DEBUG"):
                print(f"  DEBUG taleo keys={list(data)[:10]} total={total} first={reqs[:1]}")
        for q in reqs:
            cols = q.get("column") or []
            num = q.get("contestNo") or q.get("jobId")
            out.append({
                "uid": f"taleo:{host}:{num}",
                "title": cols[0] if cols else "",
                "location": cols[1] if len(cols) > 1 else "",
                "remote": False,
                "url": f"https://{host}/careersection/{section}/jobdetail.ftl?job={num}&lang=en",
                "posted_label": next((c for c in cols[2:] if isinstance(c, str) and re.search(r"\d{4}", c)), ""),
            })
        if not reqs or (total and page * max(len(reqs), 1) >= total):
            break
    src["_diag"] = f"{total} jobs in search"
    return out


def fetch_eightfold(http: Http, src: dict, matcher: Matcher, cfg: dict) -> list[dict]:
    """Eightfold career sites (e.g. lockheedmartin.eightfold.ai, caci.eightfold.ai).
    Config: url (site root), domain (e.g. lockheedmartin.com), locations (searches near each),
    optional distance (miles, default 50), query, max_pages (10 jobs per page, newest first)."""
    base = src["url"].rstrip("/")
    domain = src["domain"]
    headers = {"Accept": "application/json", "Referer": f"{base}/careers?domain={domain}"}
    max_pages = int(src.get("max_pages", 15))
    now = time.time()
    seen, out, totals = set(), [], []
    for loc in src.get("locations") or [""]:
        start, total = 0, None
        for _ in range(max_pages):
            params = {"domain": domain, "query": src.get("query", ""), "location": loc, "start": start,
                      "sort_by": "timestamp", "filter_distance": src.get("distance", 50),
                      "filter_include_remote": 1 if src.get("include_remote") else 0}
            data = (http.get(f"{base}/api/pcsx/search", params=params, headers=headers).json() or {}).get("data") or {}
            posts = data.get("positions") or []
            if total is None:
                total = data.get("count") or 0
                totals.append(f"{loc or 'all'}: {total}")
            if not posts:
                break
            for p in posts:
                pid = p.get("id")
                if pid in seen:
                    continue
                seen.add(pid)
                locs = p.get("locations") or []
                ts = p.get("postedTs") or p.get("creationTs")
                ago = int((now - ts) // 86400) if ts else None
                out.append({
                    "uid": f"ef:{domain}:{pid}",
                    "title": p.get("name") or "",
                    "location": "; ".join(locs),
                    "remote": "remote" in (p.get("workLocationOption") or "").lower()
                              or any("remote" in l.lower() for l in locs),
                    "url": base + (p.get("positionUrl") or f"/careers/job/{pid}"),
                    "posted_days_ago": ago,
                    "posted_label": "Posted " + dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%b %d") if ts else "",
                })
            start += len(posts)
            if start >= total or all(((now - (p.get("postedTs") or now)) / 86400) >= 30 for p in posts):
                break
    src["_diag"] = "jobs in search: " + ", ".join(totals)
    return out


FETCHERS = {
    "taleo": fetch_taleo,
    "applitrack": fetch_applitrack,
    "workday": fetch_workday,
    "greenhouse": fetch_greenhouse,
    "lever": fetch_lever,
    "smartrecruiters": fetch_smartrecruiters,
    "usajobs": fetch_usajobs,
    "page": fetch_page,
    "eightfold": fetch_eightfold,
}


# ----------------------------------------------------------------- alerts
class Notifier:
    def __init__(self, topic: str | None, server: str = "https://ntfy.sh", dry_run: bool = False):
        self.topic, self.server, self.dry_run = topic, server.rstrip("/"), dry_run
        self.sent: list[dict] = []

    def send(self, title: str, message: str, url: str | None = None, priority: int = 3, tags=None) -> None:
        payload = {"topic": self.topic, "title": title[:200], "message": message[:3500],
                   "priority": priority, "tags": tags or []}
        if url:
            payload["click"] = url
            payload["actions"] = [{"action": "view", "label": "Open posting", "url": url}]
        self.sent.append(payload)
        if self.dry_run or not self.topic:
            print(f"  [alert{' (not sent)' if not self.topic else ''}] {title} | {message.splitlines()[0] if message else ''}")
            return
        try:
            requests.post(self.server, json=payload, timeout=15).raise_for_status()
        except requests.RequestException as e:
            print(f"  ntfy error: {e}", file=sys.stderr)


# ----------------------------------------------------------------- run
def job_age_days(job: dict, today: dt.date) -> int | None:
    if job.get("posted_days_ago") is not None:
        return job["posted_days_ago"]
    if job.get("posted"):
        try:
            return (today - dt.date.fromisoformat(job["posted"])).days
        except ValueError:
            return None
    return None


def run(cfg: dict, data_dir: Path, http: Http, notifier: Notifier, only: str | None = None,
        dry_run: bool = False, now: dt.datetime | None = None) -> dict:
    now = now or utcnow()
    today = now.date()
    settings = cfg.get("settings", {})
    matcher = Matcher(cfg)
    area_order = list(cfg["areas"].keys())
    cat_labels = cfg["titles"].get("labels", {})

    state = load_json(data_dir / "seen.json", {"jobs": {}, "sources": {}, "started": False})
    state.setdefault("jobs", {})
    state.setdefault("sources", {})
    latest = {j["uid"]: j for j in load_json(data_dir / "latest.json", {"jobs": []}).get("jobs", [])}

    alerts: list[dict] = []
    health: list[dict] = []
    ok_sources: set[str] = set()
    still_listed: set[str] = set()
    for src in cfg["sources"]:
        name = src["name"]
        if only and only.lower() not in name.lower():
            continue
        stype = detect_type(src)
        sst = state["sources"].setdefault(name, {"initialized": False, "fails": 0})
        h = {"name": name, "type": stype, "ok": False, "fetched": 0, "matched": 0, "new": 0, "error": ""}
        print(f"- {name} ({stype})")
        try:
            jobs = FETCHERS[stype](http, src, matcher, cfg)
        except SkipSource as e:
            h["error"] = f"skipped: {e}"
            print(f"  skipped: {e}")
            health.append(h)
            continue
        except Exception as e:  # keep going; report in health.json
            sst["fails"] = sst.get("fails", 0) + 1
            h["error"] = f"{type(e).__name__}: {str(e)[:200]}"
            h["consecutive_failures"] = sst["fails"]
            print(f"  ERROR {h['error']}")
            if sst["fails"] == 3:
                notifier.send(f"Job poller: {name} is failing", f"3 runs in a row. {h['error']}", priority=2, tags=["warning"])
            health.append(h)
            continue

        h["ok"], h["fetched"] = True, len(jobs)
        if src.get("_diag"):
            h["detail"] = src.pop("_diag")
        baseline = not sst.get("initialized")
        for job in jobs:
            title = norm(job.get("title"))
            cat = matcher.category(title, bool(src.get("software")))
            if not cat and src.get("title_filter", True) is False:
                cat = src.get("default_category", "itanalyst")
            if not cat:
                continue
            area = src.get("area") or matcher.area(job.get("location", ""), job.get("remote", False))
            if not area:
                continue
            h["matched"] += 1
            uid = job["uid"]
            is_new = uid not in state["jobs"]
            if is_new:
                state["jobs"][uid] = today.isoformat()
            entry = latest.get(uid) or {
                "uid": uid,
                "first_seen": iso(now),
                "baseline": baseline,
            }
            entry.update({
                "source": name,
                "employer": job.get("employer") or src.get("employer") or name,
                "title": title,
                "category": cat,
                "category_label": cat_labels.get(cat, cat),
                "area": area,
                "area_label": cfg["areas"][area]["label"],
                "location": job.get("location") or src.get("location_label") or cfg["areas"][area]["label"],
                "url": job.get("url") or src.get("url"),
                "posted": job.get("posted") or (
                    (today - dt.timedelta(days=job["posted_days_ago"])).isoformat()
                    if job.get("posted_days_ago") is not None else None),
                "posted_label": job.get("posted_label", ""),
                "extra": job.get("extra") or src.get("extra", ""),
                "last_seen": iso(now),
            })
            latest[uid] = entry
            still_listed.add(uid)
            if is_new and not baseline:
                age = job_age_days(job, today)
                if age is None or age <= int(settings.get("alert_max_age_days", 3)):
                    h["new"] += 1
                    alerts.append(entry)
        ok_sources.add(name)
        sst.update({"initialized": True, "fails": 0, "last_ok": iso(now)})
        print(f"  {h['fetched']} jobs, {h['matched']} match, {h['new']} new" + (" (baseline, no alerts)" if baseline else ""))
        if h.get("detail"):
            print(f"  {h['detail']}")
        health.append(h)

    # ---- alerts, best area first, newest first
    def rank(e):
        return (area_order.index(e["area"]), -(dt.date.fromisoformat(e["posted"]).toordinal() if e.get("posted") else today.toordinal()))

    alerts.sort(key=rank)
    cap = int(settings.get("max_alerts_per_run", 8))
    for e in alerts[:cap]:
        a = cfg["areas"][e["area"]]
        lines = [f"{e['employer']} · {e['location']}", " · ".join(x for x in (e["category_label"], e["posted_label"], e.get("extra")) if x)]
        if a.get("note"):
            lines.append(a["note"])
        notifier.send(f"{a.get('emoji', '')} {e['title']}".strip(), "\n".join(lines), e["url"], int(a.get("priority", 3)), ["briefcase"])
    if len(alerts) > cap:
        rest = alerts[cap:]
        repo = os.environ.get("GITHUB_REPOSITORY")
        link = f"https://github.com/{repo}/blob/main/data/latest.json" if repo else None
        notifier.send(f"+{len(rest)} more new matches",
                      "\n".join(f"• {e['title']} – {e['employer']} ({e['area_label']})" for e in rest[:15]),
                      link, 3, ["briefcase"])

    ok = sum(1 for h in health if h["ok"])
    if not state.get("started") and not only:
        notifier.send("Job poller is live",
                      f"Watching {len(health)} sources ({ok} working). Saved {len(latest)} current matches as a baseline; "
                      "you'll get an alert for each new posting from now on.", priority=3, tags=["white_check_mark"])
        state["started"] = True

    # ---- drop entries a working board no longer lists (closed, or no longer matching the rules)
    latest = {u: e for u, e in latest.items() if e.get("source") not in ok_sources or u in still_listed}

    # ---- prune + save
    keep_days = int(settings.get("latest_days", 14))
    cutoff = iso(now - dt.timedelta(days=keep_days))
    latest_jobs = [e for e in latest.values() if e.get("last_seen", "") >= cutoff or e.get("first_seen", "") >= cutoff]
    latest_jobs.sort(key=lambda e: e.get("first_seen", ""), reverse=True)
    latest_jobs.sort(key=lambda e: (area_order.index(e["area"]) if e.get("area") in area_order else 99))
    old = (today - dt.timedelta(days=int(settings.get("forget_after_days", 365)))).isoformat()
    state["jobs"] = {k: v for k, v in state["jobs"].items() if v >= old}

    result = {"alerts": alerts, "health": health, "latest": latest_jobs}
    if dry_run:
        return result
    write_json(data_dir / "seen.json", state)
    write_json(data_dir / "latest.json", {
        "generated_at": iso(now),
        "note": "New entry-level IT matches from the last %d days. 'baseline' = already open when the poller "
                "started watching that source. 'last_seen' = last run the posting was still listed." % keep_days,
        "jobs": latest_jobs,
    })
    write_json(data_dir / "health.json", {"generated_at": iso(now), "sources": health})
    return result


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="print matches; send nothing, save nothing")
    ap.add_argument("--only", help="run only sources whose name contains this text")
    ap.add_argument("--config", default=str(ROOT / "config.yaml"))
    args = ap.parse_args(argv)
    if args.only:
        os.environ.setdefault("POLLER_DEBUG", "1")  # single-board runs print page details for troubleshooting
    cfg = yaml.safe_load(Path(args.config).read_text())
    notifier = Notifier(os.environ.get("NTFY_TOPIC"), os.environ.get("NTFY_SERVER", "https://ntfy.sh"), args.dry_run)
    res = run(cfg, ROOT / "data", Http(), notifier, only=args.only, dry_run=args.dry_run)
    bad = [h["name"] for h in res["health"] if not h["ok"] and not h["error"].startswith("skipped")]
    print(f"\nDone: {len(res['alerts'])} new alerts; {len(res['latest'])} matches in latest.json; "
          f"{len(bad)} source(s) failing{': ' + ', '.join(bad) if bad else ''}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
