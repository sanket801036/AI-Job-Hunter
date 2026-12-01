import os
import tempfile
from unittest.mock import patch

_db = os.path.join(tempfile.mkdtemp(), "company.db")
os.environ["DATABASE_URL"] = f"sqlite:///{_db}"

import httpx  # noqa: E402
import pytest  # noqa: E402

from app import filters  # noqa: E402
from app.judge import size_filter  # noqa: E402
from app.linkedin.company import CompanySize, fetch_size, normalise_url, parse_size  # noqa: E402

# LinkedIn's nine official bands, exactly as the company page prints them
BANDS = {
    "1 employee": (1, 1),
    "2-10 employees": (2, 10),
    "11-50 employees": (11, 50),
    "51-200 employees": (51, 200),
    "201-500 employees": (201, 500),
    "501-1,000 employees": (501, 1000),
    "1,001-5,000 employees": (1001, 5000),
    "5,001-10,000 employees": (5001, 10000),
    "10,001+ employees": (10001, None),
}


def page(band: str = "", members: int | None = None) -> str:
    size = f"<dt>Company size</dt><dd>{band}</dd>" if band else ""
    jsonld = ('<script type="application/ld+json">{"@type":"Organization",'
              f'"numberOfEmployees":{{"value":{members},"@type":"QuantitativeValue"}}}}</script>'
              if members is not None else "")
    return f"<html><body>{jsonld}<dl>{size}</dl></body></html>"


@pytest.mark.parametrize("band,bounds", BANDS.items())
def test_every_band_parses(band, bounds):
    size = parse_size(page(band))
    assert (size.minimum, size.maximum) == bounds
    assert size.band == band


def test_band_wins_over_the_member_count():
    # Optum India really shows 2,763 members against a 10,001+ band: the band is right
    size = parse_size(page("10,001+ employees", members=2763))
    assert size.minimum == 10001


def test_member_count_is_only_a_floor():
    """No band on the page: the member count undercounts, so it can accept but never reject."""
    size = parse_size(page(members=2763))
    assert size.minimum == 2763 and size.maximum is None
    assert size.over(501) is True

    size = parse_size(page(members=120))
    assert size.over(501) is None  # 120 members could still be a 1,000 person company


def test_nothing_on_the_page():
    size = parse_size(page())
    assert not size.known and size.over(501) is None


def test_over_handles_the_band_edge():
    assert CompanySize("201-500 employees", 201, 500).over(501) is False
    assert CompanySize("501-1,000 employees", 501, 1000).over(501) is True
    assert CompanySize("10,001+ employees", 10001, None).over(501) is True
    assert CompanySize("51-200 employees", 51, 200).over(501) is False
    # a band straddling the threshold cannot answer either way
    assert CompanySize("201-500 employees", 201, 500).over(400) is None


def test_normalise_url():
    assert normalise_url("https://in.linkedin.com/company/foo?trk=x") == "https://www.linkedin.com/company/foo"
    # /about/ always answers 999, so it is stripped back to the base page
    assert normalise_url("https://www.linkedin.com/company/foo/about/") == "https://www.linkedin.com/company/foo"
    assert normalise_url("") == ""


def _client(status: int, body: str = ""):
    return httpx.Client(transport=httpx.MockTransport(
        lambda request: httpx.Response(status, text=body)))


def test_fetch_size_reads_a_good_page():
    with _client(200, page("501-1,000 employees")) as c:
        assert fetch_size("https://www.linkedin.com/company/foo", client=c).minimum == 501


def test_fetch_size_returns_none_when_blocked():
    """HTTP 999 is LinkedIn refusing a logged-out visitor. Unknown, not a crash."""
    with _client(999) as c, patch("app.linkedin.company.time.sleep"):
        assert fetch_size("https://www.linkedin.com/company/foo", client=c) is None


def test_fetch_size_survives_a_network_error():
    def boom(request):
        raise httpx.ConnectError("no route")

    with httpx.Client(transport=httpx.MockTransport(boom)) as c:
        assert fetch_size("https://www.linkedin.com/company/foo", client=c) is None


def test_size_filter_decisions():
    small = CompanySize("201-500 employees", 201, 500)
    big = CompanySize("1,001-5,000 employees", 1001, 5000)

    assert size_filter(big, 501, True) is None
    assert size_filter(small, 501, True) == "company too small (201-500 employees)"
    # unknown: notify anyway, or skip, depending on the setting
    assert size_filter(None, 501, True) is None
    assert size_filter(None, 501, False) == "company size unknown"
    # the check turned off lets everything through
    assert size_filter(small, 0, False) is None


def test_size_is_fetched_once_per_company():
    """The company page blocks quickly, so a second job at the same company must
    reuse the stored size instead of asking LinkedIn again."""
    from app.db import Base, engine, init_db, session_scope

    init_db()
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)

    size = CompanySize("501-1,000 employees", 501, 1000)
    with patch.object(filters, "fetch_size", return_value=size) as fetched:
        with session_scope() as s:
            first, did_fetch = filters.company_size(s, "Big Co", "https://www.linkedin.com/company/big")
            assert first.minimum == 501 and did_fetch is True
        with session_scope() as s:
            again, did_fetch = filters.company_size(s, "big co ", "https://www.linkedin.com/company/big")
            assert again.minimum == 501 and did_fetch is False  # cache hit, name matched loosely
        assert fetched.call_count == 1


def test_unknown_size_is_retried_sooner_than_a_known_one():
    from datetime import datetime, timedelta, timezone

    from app.db import Base, engine, init_db, session_scope
    from app.models import Company

    init_db()
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)

    with session_scope() as s:
        s.add(Company(name="Quiet Co", linkedin_url="https://www.linkedin.com/company/quiet",
                      size_checked_at=datetime.now(timezone.utc) - timedelta(days=2)))

    with patch.object(filters, "fetch_size", return_value=None) as fetched:
        with session_scope() as s:
            size, _ = filters.company_size(s, "Quiet Co")
        assert size is None
        assert fetched.call_count == 1  # 2 days old and unknown -> asked again
