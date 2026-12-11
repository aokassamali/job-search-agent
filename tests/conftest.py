import json
from pathlib import Path

import pytest

from jobagent.db import initialize_db


@pytest.fixture(autouse=True)
def offline_shortlist(monkeypatch):
    from jobagent.pipeline import availability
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
