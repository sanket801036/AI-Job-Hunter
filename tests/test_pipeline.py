import os
import tempfile

_db = os.path.join(tempfile.mkdtemp(), "pipe.db")
os.environ["DATABASE_URL"] = f"sqlite:///{_db}"

from unittest.mock import patch  # noqa: E402

from app import pipeline  # noqa: E402
from app.judge import Verdict  # noqa: E402
from app.linkedin.detail import JobDetail  # noqa: E402
from app.linkedin.search import JobCard  # noqa: E402

PROFILE = {"experience_years": 3, "max_years_ok": 5, "skills": [], "locations_ok": [],
           "titles_skip": ["Principal"], "skip_companies": []}

CARDS = [
    JobCard("1", "AI Engineer", "Good Co", "Pune", "https://l/1", None),
    JobCard("2", "Principal AI Engineer", "Big Co", "Pune", "https://l/2", None),
    JobCard("3", "ML Engineer", "Other Co", "Pune", "https://l/3", None),
]


def fake_judge(title, *a, **kw):
    ok = title == "AI Engineer"
    return Verdict(is_relevant=True, eligible=ok, match_score=80 if ok else 30), "gemini"


def test_run_once_end_to_end():
    # other test modules may share the same engine; start from empty tables
    from app.db import Base, engine, init_db
    init_db()
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)

    with patch.object(pipeline, "search", return_value=CARDS), \
         patch.object(pipeline, "fetch_detail", return_value=JobDetail(description="JD", easy_apply=True)), \
         patch.object(pipeline, "judge", side_effect=fake_judge), \
         patch.object(pipeline, "send_job", return_value=True) as sent, \
         patch("app.filters.get_profile", return_value=PROFILE), \
         patch.object(pipeline.time, "sleep"):
        stats = pipeline.run_once()
        assert stats["found"] == 3
        assert stats["filtered"] == 1  # Principal
        assert stats["notified"] == 1  # only the eligible one
        assert sent.call_count == 1

        # second run: nothing new, nothing sent again
        stats = pipeline.run_once()
        assert stats["found"] == 0 and stats["notified"] == 0


def test_small_companies_are_dropped_before_the_llm():
    """The "more than 500 employees" rule must skip a small company without ever
    fetching the job description or spending an LLM call on it."""
    from app.db import Base, engine, init_db
    from app.linkedin.company import CompanySize

    init_db()
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)

    cards = [
        JobCard("10", "AI Engineer", "Big Co", "Pune", "https://l/10", None,
                company_url="https://www.linkedin.com/company/big"),
        JobCard("11", "AI Engineer", "Tiny Co", "Pune", "https://l/11", None,
                company_url="https://www.linkedin.com/company/tiny"),
        JobCard("12", "AI Engineer", "Quiet Co", "Pune", "https://l/12", None,
                company_url="https://www.linkedin.com/company/quiet"),
    ]
    sizes = {
        "https://www.linkedin.com/company/big": CompanySize("1,001-5,000 employees", 1001, 5000),
        "https://www.linkedin.com/company/tiny": CompanySize("11-50 employees", 11, 50),
        "https://www.linkedin.com/company/quiet": None,  # LinkedIn said 999
    }

    with patch.object(pipeline, "search", return_value=cards), \
         patch.object(pipeline, "fetch_detail", return_value=JobDetail(description="JD", easy_apply=True)) as detail, \
         patch.object(pipeline, "judge", side_effect=fake_judge) as judged, \
         patch.object(pipeline, "send_job", return_value=True) as sent, \
         patch("app.filters.fetch_size", side_effect=lambda url, client=None: sizes[url]), \
         patch("app.filters.get_profile", return_value=PROFILE), \
         patch.object(pipeline.time, "sleep"):
        stats = pipeline.run_once()

    assert stats["filtered"] == 1          # Tiny Co, on the size rule alone
    assert stats["judged"] == 2            # Big Co and the unknown one
    assert detail.call_count == 2          # Tiny Co's JD was never downloaded
    assert judged.call_count == 2          # and never cost a token
    assert stats["notified"] == 2          # unknown size still gets sent, per the setting
    assert sent.call_count == 2

    with pipeline.session_scope() as s:
        from app.models import Job
        tiny = s.query(Job).filter_by(company="Tiny Co").one()
        assert tiny.status == "filtered"
        assert tiny.evaluation.reason == "company too small (11-50 employees)"
        assert tiny.company_size_band == "11-50 employees"
        big = s.query(Job).filter_by(company="Big Co").one()
        assert big.company_size_band == "1,001-5,000 employees"
        quiet = s.query(Job).filter_by(company="Quiet Co").one()
        assert quiet.company_size_band == "" and quiet.status == "notified"
