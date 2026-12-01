"""Company size from LinkedIn's public company page.

The job page does not carry an employee count (its criteria are only seniority,
employment type, job function and industries), so the company page has to be read
separately. Two things learned the hard way:

* only the base URL works. `/company/<slug>/about/` answers 999 to logged-out
  visitors every single time.
* even the base URL is refused sometimes, so "size unknown" is a normal outcome,
  not an error. Callers decide what to do with it.

The page gives the size two ways. "Company size 501-1,000 employees" is LinkedIn's
official band and is what we trust. The JSON-LD `numberOfEmployees` is only the count
of members who list the company, which undercounts badly (Optum India shows 2,763
against a 10,001+ band), so it is used only to *accept* a company, never to reject
one: if even the undercount is above the threshold, the real size certainly is.
"""
import logging
import re
import time
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from app.linkedin.search import HEADERS

log = logging.getLogger(__name__)

# "Company size 10,001+ employees" / "Company size 2-10 employees" / "Company size 1 employee"
BAND_RE = re.compile(
    r"Company size\s*([0-9][0-9,]*(?:\s*-\s*[0-9][0-9,]*|\+)?)\s*(employees?)", re.I)
JSONLD_RE = re.compile(r'"numberOfEmployees"\s*:\s*\{[^{}]*?"value"\s*:\s*([0-9]+)')


@dataclass
class CompanySize:
    """`maximum` is None for an open-ended band like "10,001+"."""

    band: str = ""
    minimum: int | None = None
    maximum: int | None = None

    @property
    def known(self) -> bool:
        return self.minimum is not None

    def over(self, threshold: int) -> bool | None:
        """Is the company at least `threshold` people? None when we cannot tell."""
        if self.minimum is None:
            return None
        if self.minimum >= threshold:
            return True
        if self.maximum is not None and self.maximum < threshold:
            return False
        return None  # the band straddles the threshold, e.g. 201-500 against 400


def _int(text: str) -> int:
    return int(text.replace(",", "").strip())


def parse_size(page: str) -> CompanySize:
    """Read the size out of a company page. Empty CompanySize when it is not there."""
    text = " ".join(BeautifulSoup(page, "lxml").get_text(" ").split())
    m = BAND_RE.search(text)
    if m:
        raw = m.group(1).strip()
        band = f"{raw} {m.group(2).lower()}"
        if raw.endswith("+"):
            return CompanySize(band, _int(raw[:-1]), None)
        if "-" in raw:
            low, high = raw.split("-", 1)
            return CompanySize(band, _int(low), _int(high))
        exact = _int(raw)
        return CompanySize(band, exact, exact)

    m = JSONLD_RE.search(page)
    if m:  # undercount: a floor, never a ceiling
        value = _int(m.group(1))
        return CompanySize(f"{value}+ on LinkedIn", value, None)
    return CompanySize()


def normalise_url(url: str) -> str:
    """Drop tracking params and locale subdomains so the cache key is stable."""
    if not url:
        return ""
    parsed = urlparse(url if "//" in url else f"https://{url}")
    path = parsed.path.rstrip("/")
    if path.endswith("/about"):
        path = path[: -len("/about")]
    if not path:
        return ""
    return f"https://www.linkedin.com{path}"


def fetch_size(company_url: str, client: httpx.Client | None = None,
               retries: int = 1) -> CompanySize | None:
    """Download one company page. None means LinkedIn would not give it to us."""
    url = normalise_url(company_url)
    if not url:
        return None
    own_client = client is None
    client = client or httpx.Client(headers=HEADERS, timeout=20, follow_redirects=True)
    try:
        for attempt in range(retries + 1):
            try:
                resp = client.get(url)
            except httpx.HTTPError as e:
                log.warning("company page %s failed: %s", url, e)
                return None
            if resp.status_code == 200:
                return parse_size(resp.text)
            if resp.status_code in (429, 999) and attempt < retries:
                wait = 15 * (attempt + 1)
                log.warning("blocked on %s (HTTP %d), waiting %ds", url, resp.status_code, wait)
                time.sleep(wait)
                continue
            log.warning("company page %s returned HTTP %d", url, resp.status_code)
            return None
    finally:
        if own_client:
            client.close()
    return None
