import json
from pathlib import Path
import socket

import pytest

from jobagent.db import initialize_db


@pytest.fixture(autouse=True)
def private_home(tmp_path, monkeypatch):
    # Also covers CLI/service calls and their children using the shipped config.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


@pytest.fixture(autouse=True)
def offline_shortlist(monkeypatch):
    # Integration fixtures can use local stub servers. A changed search path
    # must never silently fall through to a real service or an owner's keys.
    for name in ("MONID_API_KEY", "EXA_API_KEY", "HEADCOUNT_LABS_API_KEY", "DISCORD_REVIEW_CHANNEL_ID"):
        monkeypatch.delenv(name, raising=False)
    original = socket.getaddrinfo

    def local_only(host, *args, **kwargs):
        if host not in (None, "localhost", "127.0.0.1", "::1", "0.0.0.0"):
            pytest.fail("Unexpected external network access during offline tests")
        return original(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", local_only)
    from jobagent.pipeline import availability, company_sites
    monkeypatch.setattr(company_sites, "_request", lambda *a, **kw: (403, {}, ""))
    monkeypatch.setattr(availability, "probe", lambda url, title, now: availability.Availability("active", "fixture", url))
    # Tests must never use the developer's subscription, including from a signed-in CLI.
    monkeypatch.setenv("JOBAGENT_SHORTLIST_PROVIDER", "local")
    monkeypatch.setenv("JOBAGENT_SHORTLIST_FALLBACK", "local")


@pytest.fixture(scope="session")
def sample_data() -> Path:
    return Path(__file__).resolve().parents[1] / "sample_data"


@pytest.fixture
def postings(sample_data: Path) -> list[dict]:
    return json.loads((sample_data / "postings.json").read_text(encoding="utf-8"))


@pytest.fixture
def database(tmp_path: Path) -> Path:
    path = tmp_path / "agent.db"
    initialize_db(path)
    return path


@pytest.fixture
def suggestions(database, monkeypatch):
    from datetime import UTC, datetime, timedelta
    from contact_scenarios import CASES, person
    from jobagent import applications, outreach
    from jobagent.db import SCORE_REVISION, connect_db
    from jobagent.pipeline import contacts

    now = datetime.now(UTC)
    job = next(c[1] for c in CASES if c[0] == "two reasons")
    with connect_db(database) as db:
        db.execute("""INSERT INTO jobs(id,source,company,title,raw_text,url,dedupe_key,posted_at)
                    VALUES(1,'lever',?,?,?,?,'alpha',?)""", (job["company"], job["title"], job["raw_text"],
                    job["url"], (now - timedelta(hours=4)).isoformat()))
        db.execute("INSERT INTO picks VALUES(1,?,'ds',1,NULL,?,?)",
                   (str(now.astimezone(outreach.ZONE).date()), SCORE_REVISION, now.isoformat()))
        db.execute("INSERT INTO job_availability VALUES(1,?,'active','link',?,?,?,NULL)",
                   (job["url"], job["url"], now.timestamp(), now.timestamp()+3600))
        applications.index_link(db, 1, job["url"])
    monkeypatch.setenv("MONID_API_KEY", "fixture")
    monkeypatch.setattr(contacts.Directory, "read", lambda self, kind, *a, **kw:
                        [person("Data Scientist, Credit Risk"), person("Data Science Recruiter", "bob")]
                        if kind.endswith("/search") else [])
    return contacts.research(database, [1], outreach.ZONE)[0]


@pytest.fixture
def metro_config(tmp_path, sample_data):
    """An existing installation with the earlier market list and no scope key."""
    from jobagent.pipeline.markets import SEARCH_LOCATIONS
    config = json.loads((sample_data.parent / "config.yaml").read_text())
    config["location"] = dict(radius_miles=50, markets=list(SEARCH_LOCATIONS),
                              core_markets=["sf_bay", "san_diego", "nyc", "chicago", "seattle"])
    path = tmp_path / "metro.yaml"
    path.write_text(json.dumps(config))
    return path


@pytest.fixture
def market_config(tmp_path, metro_config):
    """Exercise the optional higher city floor independently of the default."""
    config = json.loads(metro_config.read_text())
    config["location"]["secondary_minimum_work_alignment"] = 8
    path = tmp_path / "markets.yaml"
    path.write_text(json.dumps(config))
    return path
