"""Where postings come from. Each source returns a list of Posting or raises SourceError.

- NVIDIA (Workday) and Wiz (Greenhouse): the public JSON their career sites use.
- Techmap: a public list of Israeli tech openings, updated daily on GitHub.
  Many of its links go to LinkedIn. Those are passed on as links and never
  fetched (LinkedIn's terms forbid scraping).
- Claude web search lives in app/search/ai.py, since it needs the API client.
"""

import csv
import io
import re
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import timedelta
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import httpx
from bs4 import BeautifulSoup

from app.scoring.normalize import normalize_company, normalize_title
from app.services.jd_fetch import MIN_JD_CHARS, fetch_jd, html_to_text
from app.timeutil import today_local

TECHMAP_URL = "https://raw.githubusercontent.com/mluggy/techmap/main/jobs/{name}.csv"
TECHMAP_FILES = ("software", "security", "hardware", "qa", "devops", "data-science")
TECHMAP_MAX_AGE_DAYS = 45
GREENHOUSE_BOARDS = {"Wiz": "wizinc"}
WORKDAY_API = "https://nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/NVIDIAExternalCareerSite"
WORKDAY_SITE = "https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite"
WORKDAY_ISRAEL = "2fcb99c455831013ea52bbe14cf9326c"
WORKDAY_PAGE = 20
WORKDAY_MAX_PAGES = 20
# The site answers 429 when requests come in quick succession.
WORKDAY_PAUSE_SECONDS = 1.5

_ISRAEL_RE = re.compile(
    r"israel|tel[\s-]?aviv|herzliya|haifa|ra'?anana|yokneam|jerusalem|petah|rehovot|be'?er|ישראל|תל אביב", re.I
)
# Only these sites are fetched for a full description. Links found by a web
# search are not opened from the server, whatever they point at.
_FETCHABLE = ("comeet.com", "comeet.co", "lever.co", "greenhouse.io")


class SourceError(Exception):
    pass


@dataclass(frozen=True)
class Posting:
    source: str
    company: str
    title: str
    url: str
    location: str = ""
    level: str = ""
    text: str = ""

    @property
    def dedupe_key(self) -> str:
        """The same job is often listed by several sources, so the link isn't part of the key."""
        return f"{normalize_company(self.company)}|{normalize_title(self.title)}"[:500]


def clean_url(url: str) -> str:
    """Drop utm_* tracking parameters. Returns "" for anything that isn't a web link."""
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    query = [(k, v) for k, v in parse_qsl(parsed.query) if not k.lower().startswith("utm_")]
    return urlunparse(parsed._replace(query=urlencode(query), fragment=""))


def _get(client: httpx.Client, url: str) -> httpx.Response:
    try:
        response = client.get(url)
        response.raise_for_status()
        return response
    except httpx.HTTPStatusError as exc:
        raise SourceError(f"HTTP {exc.response.status_code}") from exc
    except httpx.HTTPError as exc:
        raise SourceError(type(exc).__name__) from exc


def nvidia(client: httpx.Client) -> list[Posting]:
    postings: list[Posting] = []
    for page in range(WORKDAY_MAX_PAGES):
        if page:
            time.sleep(WORKDAY_PAUSE_SECONDS)
        body = {
            "appliedFacets": {"locationHierarchy1": [WORKDAY_ISRAEL]},
            "limit": WORKDAY_PAGE, "offset": page * WORKDAY_PAGE, "searchText": "",
        }
        try:
            response = client.post(f"{WORKDAY_API}/jobs", json=body)
            response.raise_for_status()
            jobs = response.json()["jobPostings"]
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            if postings:
                break  # keep the pages already read; the next scan gets the rest
            limited = isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429
            raise SourceError("too many requests, will try again next scan" if limited else type(exc).__name__) from exc
        for job in jobs:
            if job.get("title") and job.get("externalPath"):
                postings.append(Posting("NVIDIA careers", "NVIDIA", job["title"],
                                        WORKDAY_SITE + job["externalPath"], job.get("locationsText") or "Israel"))
        if len(jobs) < WORKDAY_PAGE:
            break
    return postings


def greenhouse(client: httpx.Client) -> list[Posting]:
    postings: list[Posting] = []
    for company, board in GREENHOUSE_BOARDS.items():
        response = _get(client, f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs?content=true")
        try:
            jobs = response.json()["jobs"]
        except (ValueError, KeyError) as exc:
            raise SourceError("unexpected reply") from exc
        for job in jobs:
            location = (job.get("location") or {}).get("name") or ""
            url = clean_url(job.get("absolute_url") or "")
            if not url or not _ISRAEL_RE.search(location):
                continue
            # The description arrives as HTML that is itself HTML-escaped.
            html = BeautifulSoup(job.get("content") or "", "html.parser").get_text()
            text = html_to_text(BeautifulSoup(html, "html.parser"))
            postings.append(Posting(f"{company} careers", company, job.get("title") or "", url, location, text=text))
    return postings


def techmap(client: httpx.Client) -> list[Posting]:
    oldest = (today_local() - timedelta(days=TECHMAP_MAX_AGE_DAYS)).isoformat()
    postings: list[Posting] = []
    for name in TECHMAP_FILES:
        response = _get(client, TECHMAP_URL.format(name=name))
        for row in csv.DictReader(io.StringIO(response.content.decode("utf-8-sig", errors="replace"))):
            url = clean_url(row.get("url") or "")
            if not url or not row.get("title") or not row.get("company") or (row.get("updated") or "") < oldest:
                continue
            postings.append(Posting("Techmap", row["company"], row["title"], url,
                                    row.get("city") or "", row.get("level") or ""))
    if not postings:
        raise SourceError("the list was empty")
    return postings


# Order matters: when two sources list the same job, the earlier one is kept,
# so official career pages come before the general list.
SOURCES: dict[str, Callable[[httpx.Client], list[Posting]]] = {
    "NVIDIA": nvidia,
    "Wiz": greenhouse,
    "Techmap": techmap,
}


def with_description(posting: Posting, client: httpx.Client) -> Posting:
    """Fetch the full job text when the site allows it. Failure just means no text."""
    if posting.text:
        return posting
    if posting.url.startswith(WORKDAY_SITE):
        time.sleep(WORKDAY_PAUSE_SECONDS)
        try:
            data = _get(client, WORKDAY_API + posting.url.removeprefix(WORKDAY_SITE)).json()
            html = data["jobPostingInfo"]["jobDescription"]
        except (SourceError, ValueError, KeyError, TypeError):
            return posting
        text = html_to_text(BeautifulSoup(html or "", "html.parser"))
        return replace(posting, text=text) if len(text) >= MIN_JD_CHARS else posting
    host = (urlparse(posting.url).hostname or "").lower()
    if any(host == site or host.endswith("." + site) for site in _FETCHABLE):
        result = fetch_jd(posting.url, client)
        if result.status == "fetched":
            return replace(posting, text=result.text)
    return posting


def new_client() -> httpx.Client:
    # The system certificate store: antivirus HTTPS scanning adds its certificate there, not to certifi.
    return httpx.Client(timeout=20, follow_redirects=True, verify=ssl.create_default_context(), headers={
        "User-Agent": "Mozilla/5.0 (compatible; personal-job-tracker)", "Accept-Language": "en,he;q=0.8",
    })


