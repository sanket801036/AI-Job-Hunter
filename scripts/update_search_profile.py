"""Update a search profile's keywords directly in the database.

`ensure_default_profile()` only creates the "AI Engineer" profile once, on the
very first run when the jobs table is empty. After that, changing
SEARCH_KEYWORDS in .env or the GitHub Actions workflow has no effect: the row
already exists and nothing re-syncs it. This showed up as a real miss - a
"Python Ai ML Dev" role at Apptunix that LinkedIn only returns under the
"GenAI Engineer" keyword was never searched for, because the live profile had
been stuck on a single keyword, "AI Engineer", since its first run.

Usage:
  python scripts/update_search_profile.py "AI Engineer" \
      "AI Engineer,GenAI Engineer,LLM Engineer,Applied AI Engineer,Python AI ML Developer,Machine Learning Engineer"
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from sqlalchemy import select

from app.db import init_db, session_scope
from app.models import SearchProfile


def main() -> None:
    if len(sys.argv) != 3:
        sys.exit('Usage: python scripts/update_search_profile.py "<profile name>" "<comma,separated,keywords>"')
    name, keywords = sys.argv[1], sys.argv[2]
    init_db()
    with session_scope() as session:
        profile = session.scalar(select(SearchProfile).where(SearchProfile.name == name))
        if profile is None:
            session.add(SearchProfile(name=name, keywords=keywords))
            print(f"created profile {name!r} with keywords: {keywords}")
        else:
            before = profile.keywords
            profile.keywords = keywords
            print(f"{name!r}: {before!r} -> {keywords!r}")


if __name__ == "__main__":
    main()
