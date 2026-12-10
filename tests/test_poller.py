import copy
import datetime as dt
import json
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import poller  # noqa: E402

CFG = yaml.safe_load((Path(__file__).resolve().parents[1] / "config.yaml").read_text())
M = poller.Matcher(CFG)


@pytest.mark.parametrize("title,cat", [
    ("IT Support Technician", "helpdesk"),
    ("Service Desk Analyst I", "helpdesk"),
    ("Help Desk Technician II", "helpdesk"),            # Level II allowed for help desk
    ("Desktop Technician Associate", "helpdesk"),
    ("District Technology Technician", "helpdesk"),
    ("Technology Support Specialist I", "helpdesk"),
    ("Systems Analyst I - Entry Level (Entry-Level IT Support Technician)", "helpdesk"),
    ("NOC Technician", "noc"),
    ("Network Operations Center (NOC) Analyst", "noc"),
    ("Associate I, Production Operations", "noc"),
    ("Network Technician I/II", "network"),             # I/II counts as level I
    ("Junior Network Administrator", "network"),
    ("Telecommunications Specialist", "network"),
    ("Associate Triage Analyst", "soc"),
    ("Cybersecurity Engineering Residency Program", "soc"),
    ("SOC Analyst Tier 1", "soc"),
    ("SCADA Technician", "ot"),
    ("OT Network Technician", "ot"),
    ("Data Center Technician I – Entry Level", "datacenter"),
    ("Clearable Data Center Technician, ADC InfraOps DCO", "datacenter"),
    ("Associate Cloud Support Engineer", "cloud"),
    ("Junior DevOps Engineer", "cloud"),
    ("Identity and Access Management Analyst I", "iamgrc"),
    ("Junior Systems Administrator", "sysadmin"),
    ("IT Field Technician", "field"),
    ("Information Technology Specialist (CUSTSPT)", "itanalyst"),
    ("IT Analyst I", "itanalyst"),
    ("Technology Apprentice – Mainframe Systems Administrator", "sysadmin"),
])
def test_title_matches(title, cat):
    assert M.category(title) == cat


@pytest.mark.parametrize("title", [
    "Senior Network Engineer", "Sr. Systems Administrator", "IT Manager", "Network Engineer II",
    "Systems Administrator III", "NOC Tier 3 Engineer", "Software Engineer, New Grad", "Registered Nurse - ICU",
    "HVAC Field Service Technician", "Pharmacy Technician", "EHR Support Specialist", "EDI L1 Support",
    "Business Systems Analyst", "Electric Distribution System Operator", "Substation Technician",
    "IT Intern", "Account Executive", "Security Officer", "Surgical Technician", "Teacher - Computer Science",
    "Supervisory IT Specialist", "Network Architect", "Fire Alarm Technician",
    "2027 Management Development Program - Consumer Credit Risk", "Ecosystem Support Specialist (Hybrid)",
])
def test_title_rejects(title):
    assert M.category(title) is None


@pytest.mark.parametrize("title,cat", [
    ("Junior Software Engineer - Colorado Springs", "software"),
    ("Software Engineer Associate - Secret Clearance", "software"),
    ("Early Career Software Developer", "software"),
    ("Software Engineer I", "software"),
    ("Entry Level Software Developer", "software"),
    ("Help Desk Technician", "helpdesk"),                 # IT titles still match on defense boards
    ("Software Engineer II", None),                       # level 2 skipped
    ("Senior Software Engineer", None),
    ("Software Engineer", None),                          # no entry-level word
    ("Principal Software Architect", None),
    ("Software Test Engineer I", None),                   # test engineering stays excluded
])
def test_software_titles_on_defense_boards(title, cat):
    assert M.category(title, software=True) == cat


def test_software_titles_still_skipped_elsewhere():
    assert M.category("Junior Software Engineer") is None
    assert M.category("Software Engineer I") is None


def test_run_uses_software_flag(tmp_path, monkeypatch):
    jobs = [{"uid": "x:1", "title": "Junior Software Engineer", "location": "Colorado Springs, CO", "url": "u"}]
    monkeypatch.setitem(poller.FETCHERS, "fake", lambda *a: [dict(j) for j in jobs])
    cfg = copy.deepcopy(CFG)
    cfg["sources"] = [{"name": "A (defense)", "type": "fake", "software": True, "extra": "Check clearance"},
                      {"name": "B", "type": "fake"}]
    res = poller.run(cfg, tmp_path, None, poller.Notifier(None, dry_run=True), dry_run=True)
    got = {e["source"]: e for e in res["latest"]}
    assert set(got) == {"A (defense)"}
    assert got["A (defense)"]["category"] == "software" and got["A (defense)"]["extra"] == "Check clearance"


def test_defense_sources_flagged():
    defense = [s for s in CFG["sources"] if "(defense)" in s["name"]]
    assert len(defense) >= 15
    assert all(s.get("software") for s in defense)


@pytest.mark.parametrize("loc,remote,area", [
    ("Colorado Springs, CO", False, "cos"),
    ("Peterson SFB, Colorado", False, "cos"),
    ("Monument, CO", False, "cos"),
    ("Buffalo, NY", False, "buf"),
    ("East Aurora, New York", False, "buf"),
    ("Fort Collins, CO", False, "foco"),
    ("US-CO-Loveland", False, "foco"),
    ("Helena, MT", False, "hel"),
    ("JBSA Lackland, Texas", False, "sa"),
    ("Remote - United States", False, "remote"),
    ("Chicago, IL", True, None),                         # remote flag but tied to another state
    ("USA - Remote", False, "remote"),
    ("Colorado Remote Work, More...", False, "remote"),
    ("Minnesota Remote Work, More...", False, None),
    ("United Kingdom - Remote", False, None),
    ("Remote", True, "remote"),
    ("Aurora, CO", False, "den"),
    ("US:CO:Aurora", False, "den"),
    ("Westminster, Colorado", False, "den"),
    ("Westminster, MD", False, None),
    ("Aurora, IL", False, None),
    ("Dallas, TX", False, None),
    ("2 Locations", False, None),
])
def test_areas(loc, remote, area):
    assert M.area(loc, remote) == area


def test_workday_endpoints():
    assert poller.workday_endpoints("https://csusystem.wd12.myworkdayjobs.com/fortcollins_careers") == (
        "https://csusystem.wd12.myworkdayjobs.com/wday/cxs/csusystem/fortcollins_careers",
        "https://csusystem.wd12.myworkdayjobs.com/fortcollins_careers")
    assert poller.workday_endpoints("https://mtb.wd5.myworkdayjobs.com/en-US/Campus/job/x")[0] == \
        "https://mtb.wd5.myworkdayjobs.com/wday/cxs/mtb/Campus"
    assert poller.workday_endpoints("https://wd5.myworkdaysite.com/recruiting/asd/ASD20") == (
        "https://wd5.myworkdaysite.com/wday/cxs/asd/ASD20",
        "https://wd5.myworkdaysite.com/recruiting/asd/ASD20")


def test_workday_candidates():
    assert poller.workday_api_candidates("https://usaa.wd1.myworkdayjobs.com/USAAJOBSWD") == [
        ("https://wd1.myworkdaysite.com/wday/cxs/usaa/USAAJOBSWD", "https://wd1.myworkdaysite.com/recruiting/usaa/USAAJOBSWD"),
        ("https://usaa.wd1.myworkdayjobs.com/wday/cxs/usaa/USAAJOBSWD", "https://usaa.wd1.myworkdayjobs.com/USAAJOBSWD"),
    ]
    assert len(poller.workday_api_candidates("https://wd5.myworkdaysite.com/recruiting/asd/ASD20")) == 1


def test_workday_prefers_myworkdaysite(monkeypatch):
    monkeypatch.setattr(poller.time, "sleep", lambda s: None)
    site_api = "https://wd1.myworkdaysite.com/wday/cxs/usaa/USAAJOBSWD"
    posts = [{"title": "Help Desk Analyst", "externalPath": "/job/x/Help-Desk-Analyst_R9", "locationsText": "Colorado Springs, CO",
              "postedOn": "Posted Today"}]
    http = FakeHttp([("POST", site_api + "/jobs", wd_page(posts))])
    src = {"name": "USAA", "url": "https://usaa.wd1.myworkdayjobs.com/USAAJOBSWD"}
    jobs = poller.fetch_workday(http, src, M, CFG)
    assert [j["url"] for j in jobs] == ["https://usaa.wd1.myworkdayjobs.com/USAAJOBSWD/job/x/Help-Desk-Analyst_R9"]
    assert "myworkdaysite" in src["_diag"]
    assert all(c[1].startswith(site_api) for c in http.calls)


def test_detect_type():
    assert poller.detect_type({"url": "https://job-boards.greenhouse.io/x"}) == "greenhouse"
    assert poller.detect_type({"url": "https://jobs.lever.co/x"}) == "lever"
    assert poller.detect_type({"url": "https://careers.smartrecruiters.com/EntCreditUnion1"}) == "smartrecruiters"
    assert poller.detect_type({"url": "https://usaa.wd1.myworkdayjobs.com/USAAJOBSWD"}) == "workday"
    assert poller.detect_type({"url": "https://example.org/jobs"}) == "page"


# ------------------------------------------------------------------ fake network
class Resp:
    status_code = 200

    def __init__(self, payload):
        self.payload = payload
        self.text = payload if isinstance(payload, str) else json.dumps(payload)

    def json(self):
        return self.payload if not isinstance(self.payload, str) else json.loads(self.payload)


class FakeHttp:
    def __init__(self, routes):
        self.routes = routes  # list of (method, url_prefix, payload or callable(kw)->payload)
        self.calls = []

    def _find(self, method, url, kw):
        self.calls.append((method, url, kw))
        for m, prefix, payload in self.routes:
            if m == method and url.startswith(prefix):
                return Resp(payload(kw) if callable(payload) else payload)
        raise poller.requests.HTTPError(f"404 {url}")

    def get(self, url, **kw):
        return self._find("GET", url, kw)

    def post(self, url, **kw):
        return self._find("POST", url, kw)


WD_API = "https://usaa.wd1.myworkdayjobs.com/wday/cxs/usaa/USAAJOBSWD"


def wd_page(posts):
    def handler(kw):
        off = kw["json"]["offset"]
        return {"total": len(posts), "jobPostings": posts[off:off + 20]}
    return handler


APPLITRACK_HTML = """
<html><head><script>var x='Help Desk';</script></head><body>
<ul class='postingsList'>
 <li><span class='title'>Technology Technician</span><span>JobID: 4096</span><span>Date Posted: 11/29/2026</span></li>
 <li><span class='title'>Bus Driver</span><span>JobID: 4097</span></li>
</ul></body></html>"""

GOVJOBS_HTML = """
<ul><li><a class="item-details-link" href="/careers/coloradosprings/jobs/4512345/it-support-technician?x=1">IT Support Technician</a></li>
<li><a href="/careers/coloradosprings/jobs/4512346/accountant">Accountant II</a></li>
<li><a href="/help">IT Help Desk</a></li></ul>"""


def make_cfg(sources):
    cfg = copy.deepcopy(CFG)
    cfg["sources"] = sources
    return cfg


SOURCES = [
    {"name": "USAA", "url": "https://usaa.wd1.myworkdayjobs.com/USAAJOBSWD"},
    {"name": "Habitat", "url": "https://job-boards.greenhouse.io/habitathealth"},
    {"name": "USAJOBS COS", "type": "usajobs", "area": "cos", "title_filter": False,
     "params": {"LocationName": "Colorado Springs, Colorado"}},
    {"name": "D49", "type": "page", "url": "https://www.applitrack.com/d49/onlineapp/default.aspx?all=1", "area": "cos"},
    {"name": "City COS", "type": "page", "url": "https://www.governmentjobs.com/careers/home/index?agency=coloradosprings",
     "link_pattern": r"/jobs/\d+", "link_base": "https://www.governmentjobs.com", "area": "cos"},
]


def usajobs_payload(items):
    return {"SearchResult": {"SearchResultItems": [
        {"MatchedObjectId": i, "MatchedObjectDescriptor": {
            "PositionTitle": t, "OrganizationName": "Space Force", "PositionLocationDisplay": "Peterson SFB, Colorado",
            "PositionURI": f"https://www.usajobs.gov/job/{i}", "PublicationStartDate": "2026-11-30T00:00:00",
            "ApplicationCloseDate": "2026-12-14T23:59:59", "JobGrade": [{"Code": "GS"}],
            "UserArea": {"Details": {"LowGrade": low, "HighGrade": high, "HiringPath": ["public"]}}}}
        for i, t, low, high in items]}}


def routes(wd_posts, gh_jobs, us_items, at_html=APPLITRACK_HTML, gov_html=GOVJOBS_HTML):
    return [
        ("POST", WD_API + "/jobs", wd_page(wd_posts)),
        ("GET", WD_API + "/job/", {"jobPostingInfo": {"location": "San Antonio, TX", "additionalLocations": ["Colorado Springs, CO"]}}),
        ("GET", "https://boards-api.greenhouse.io/v1/boards/habitathealth/jobs", {"jobs": gh_jobs}),
        ("GET", "https://data.usajobs.gov/api/search", usajobs_payload(us_items)),
        ("GET", "https://www.applitrack.com/d49/", at_html),
        ("GET", "https://www.governmentjobs.com/careers/home/index", gov_html),
    ]


def test_full_run_baseline_then_alerts(tmp_path, monkeypatch):
    monkeypatch.setenv("USAJOBS_API_KEY", "k")
    monkeypatch.setenv("USAJOBS_EMAIL", "e@example.com")
    monkeypatch.setattr(poller.time, "sleep", lambda s: None)
    now1 = dt.datetime(2026, 11, 30, 15, 0, tzinfo=dt.timezone.utc)
    wd = [
        {"title": "IT Support Technician", "externalPath": "/job/San-Antonio-TX/IT-Support-Technician_R0001",
         "locationsText": "San Antonio, TX", "postedOn": "Posted 5 Days Ago"},
        {"title": "Claims Adjuster", "externalPath": "/job/x/Claims-Adjuster_R0002", "locationsText": "San Antonio, TX",
         "postedOn": "Posted Today"},
    ]
    gh = [{"id": 1, "title": "IT Associate", "location": {"name": "Remote"}, "absolute_url": "https://gh/1"}]
    us = [("100", "Information Technology Specialist (CUSTSPT)", "07", "09"),
          ("101", "IT Specialist (INFOSEC)", "11", "11")]   # GS-11 dropped
    cfg = make_cfg(SOURCES)

    n1 = poller.Notifier(None)
    res1 = poller.run(cfg, tmp_path, FakeHttp(routes(wd, gh, us)), n1, now=now1)
    assert res1["alerts"] == []                     # first run = baseline
    assert [a["title"] for a in n1.sent] == ["Job poller is live"]
    assert all(h["ok"] for h in res1["health"])
    titles = {j["title"] for j in res1["latest"]}
    assert titles == {"IT Support Technician", "IT Associate", "Information Technology Specialist (CUSTSPT)",
                      "Technology Technician"}
    # governmentjobs nav link "IT Help Desk" is not a /jobs/ link -> ignored; IT Support Technician counted once
    assert sum(1 for j in res1["latest"] if j["title"] == "IT Support Technician") == 2  # USAA + City (different uids)

    # second run: new postings appear
    now2 = now1 + dt.timedelta(hours=1)
    wd2 = wd + [
        {"title": "Desktop Support Technician", "externalPath": "/job/x/Desktop-Support-Technician_R0003",
         "locationsText": "2 Locations", "postedOn": "Posted Today"},
        {"title": "Network Technician", "externalPath": "/job/x/Network-Technician_R0004",
         "locationsText": "Colorado Springs, CO", "postedOn": "Posted 30+ Days Ago"},   # too old to alert
        {"title": "NOC Analyst", "externalPath": "/job/x/NOC-Analyst_R0005",
         "locationsText": "Dallas, TX", "postedOn": "Posted Today"},                     # not his area
    ]
    us2 = us + [("102", "Telecommunications Specialist", "05", "07")]
    at2 = APPLITRACK_HTML.replace("</ul>", "<li><span class='title'>Network Technician</span></li></ul>")
    n2 = poller.Notifier(None)
    res2 = poller.run(cfg, tmp_path, FakeHttp(routes(wd2, gh, us2, at_html=at2)), n2, now=now2)
    alerted = [a["title"] for a in res2["alerts"]]
    assert sorted(alerted) == sorted(["Desktop Support Technician", "Telecommunications Specialist", "Network Technician"])
    # COS first (multi-location job resolved to include Colorado Springs -> cos)
    assert {a["area"] for a in res2["alerts"]} == {"cos"}
    assert len(n2.sent) == 3 and all(p["click"] for p in n2.sent)

    # third run: nothing new -> no alerts; state persisted
    n3 = poller.Notifier(None)
    res3 = poller.run(cfg, tmp_path, FakeHttp(routes(wd2, gh, us2, at_html=at2)), n3, now=now2 + dt.timedelta(hours=1))
    assert res3["alerts"] == [] and n3.sent == []
    latest = json.loads((tmp_path / "latest.json").read_text())
    assert latest["jobs"][0]["area"] == "cos"
    assert (tmp_path / "health.json").exists() and (tmp_path / "seen.json").exists()


def test_failing_source_and_skip(tmp_path, monkeypatch):
    monkeypatch.delenv("USAJOBS_API_KEY", raising=False)
    monkeypatch.setattr(poller.time, "sleep", lambda s: None)
    cfg = make_cfg([SOURCES[0], SOURCES[2]])
    http = FakeHttp([])  # everything 404s
    n = poller.Notifier(None)
    for i in range(3):
        res = poller.run(cfg, tmp_path, http, n, now=dt.datetime(2026, 11, 30, 15 + i, tzinfo=dt.timezone.utc))
    h = {x["name"]: x for x in res["health"]}
    assert h["USAA"]["ok"] is False and h["USAA"]["consecutive_failures"] == 3
    assert h["USAJOBS COS"]["error"].startswith("skipped")
    assert any("failing" in p["title"] for p in n.sent)


def test_alert_cap_digest(tmp_path, monkeypatch):
    monkeypatch.setattr(poller.time, "sleep", lambda s: None)
    cfg = make_cfg([SOURCES[0]])
    cfg["settings"]["max_alerts_per_run"] = 2
    base = [{"title": "IT Support Technician", "externalPath": "/job/x/A_R1", "locationsText": "Buffalo, NY", "postedOn": "Posted Today"}]
    poller.run(cfg, tmp_path, FakeHttp(routes(base, [], [])), poller.Notifier(None))
    more = base + [{"title": f"Help Desk Analyst {'ABCD'[i]}", "externalPath": f"/job/x/B_R{i+10}", "locationsText": "Buffalo, NY",
                    "postedOn": "Posted Today"} for i in range(4)]
    n = poller.Notifier(None)
    res = poller.run(cfg, tmp_path, FakeHttp(routes(more, [], [])), n)
    assert len(res["alerts"]) == 4
    assert len(n.sent) == 3 and n.sent[-1]["title"] == "+2 more new matches"


def test_icims_title_label_is_stripped(monkeypatch):
    html = '<a href="/jobs/123/x/job">Title Network Engineer</a><a href="/jobs/124/y/job">External Job Posting Title SITEC - PC Technician</a>'
    class R:
        status_code, text = 200, html
    class H:
        def get(self, url, **kw): return R()
    src = {"name": "t", "type": "page", "url": "https://x.icims.com/jobs/search", "link_pattern": r"/jobs/\d+/"}
    titles = [j["title"] for j in poller.fetch_page(H(), src, M, CFG)]
    assert titles == ["Network Engineer", "SITEC - PC Technician"]


def test_csu_employer_sources():
    csu = [s for s in CFG["sources"] if "(CSU employer)" in s["name"]]
    assert len(csu) >= 8
    names = " ".join(s["name"] for s in csu)
    for emp in ("Lockheed", "United Launch Alliance", "Comcast", "Schwab", "Spectrum"):
        assert emp in names
    for s in csu:
        if s.get("type") == "page":
            assert s.get("area") in CFG["areas"]   # page boards give no location, so the area must be set
            assert s.get("link_pattern")
    lm = [s for s in csu if s.get("employer") == "Lockheed Martin"]
    assert lm and all(s["type"] == "eightfold" and s.get("software") and s.get("locations") for s in lm)


@pytest.mark.parametrize("title,software,expected", [
    ("Software Engineer Asc - Early Career", True, "software"),
    ("Software Engineer Asc - E1", True, "software"),
    ("Software Engineer - E2", True, None),
    ("Systems Administration Asc.", False, "sysadmin"),
    ("Systems Engineer-IT - E2", False, None),
    ("Systems Engineer-IT Asc - E1", False, "sysadmin"),
    ("Systems Administration Sr - E3", False, None),
    ("Cyber Systems Security Engineering - E2", False, None),
    ("Cyber Security Engineer Asc - E1", False, "soc"),
    ("Software Engineer Sr Stf - E5", True, None),
    ("Network Administrator 3", False, None),
    ("CI/CD Infrastructure Software Engineer 1", True, "software"),
])
def test_lockheed_level_codes(title, software, expected):
    assert M.category(title, software) == expected


class _FakeResp:
    def __init__(self, data):
        self._d = data

    def json(self):
        return self._d


class _FakeHttp:
    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def get(self, url, params=None, headers=None):
        self.calls.append((url, dict(params or {})))
        return _FakeResp(self.pages[len(self.calls) - 1])


def test_fetch_eightfold_parses_and_pages():
    now = int(dt.datetime.now(dt.timezone.utc).timestamp())
    pos = lambda i, name, locs, days=1, opt="onsite": {
        "id": i, "name": name, "locations": locs, "postedTs": now - days * 86400,
        "workLocationOption": opt, "positionUrl": f"/careers/job/{i}"}
    pages = [
        {"data": {"count": 12, "positions": [pos(n, f"Job {n}", ["Colorado Springs, CO"]) for n in range(10)]}},
        {"data": {"count": 12, "positions": [pos(10, "Software Engineer Asc - E1", ["Littleton, CO", "Remote"], opt="remote_local"),
                                             pos(0, "Job 0", ["Colorado Springs, CO"])]}},
    ]
    http = _FakeHttp(pages)
    src = {"name": "LM", "url": "https://lockheedmartin.eightfold.ai/", "domain": "lockheedmartin.com",
           "locations": ["Colorado Springs, CO"]}
    jobs = poller.fetch_eightfold(http, src, M, CFG)
    assert len(jobs) == 11                      # duplicate id 0 skipped
    assert http.calls[1][1]["start"] == 10      # second page asked from 10
    assert http.calls[0][0] == "https://lockheedmartin.eightfold.ai/api/pcsx/search"
    j = jobs[-1]
    assert j["uid"] == "ef:lockheedmartin.com:10"
    assert j["url"] == "https://lockheedmartin.eightfold.ai/careers/job/10"
    assert j["remote"] is True and j["location"] == "Littleton, CO; Remote"
    assert j["posted_days_ago"] == 1


def test_fetch_eightfold_stops_on_old_posts():
    now = int(dt.datetime.now(dt.timezone.utc).timestamp())
    old = [{"id": i, "name": "x", "locations": [], "postedTs": now - 40 * 86400} for i in range(10)]
    http = _FakeHttp([{"data": {"count": 500, "positions": old}}])
    jobs = poller.fetch_eightfold(http, {"name": "x", "url": "https://a.eightfold.ai", "domain": "a.com"}, M, CFG)
    assert len(jobs) == 10 and len(http.calls) == 1


def test_title_cut_cleans_radancy_link_text():
    html = ('<a href="/job/centennial/desktop/1/2">Desktop Support Technician Centennial, CO Information Technology 12/08/2026</a>'
            '<a href="/job/buffalo/field-tech/1/3">Full Time Field Technician I Field Operations Buffalo, NY VIEW JOB</a>')
    class R:
        status_code, text = 200, html
    class H:
        def get(self, url, **kw): return R()
    srcs = {s["name"]: s for s in CFG["sources"]}
    a = dict(srcs["Comcast Denver metro (CSU employer)"], link_pattern="/job/")
    b = dict(srcs["Spectrum Buffalo (CSU employer)"], link_pattern="/job/")
    assert [j["title"] for j in poller.fetch_page(H(), a, M, CFG)][0] == "Desktop Support Technician"
    titles_b = [j["title"] for j in poller.fetch_page(H(), b, M, CFG)]
    assert titles_b and titles_b[-1].startswith("Field Technician I")
