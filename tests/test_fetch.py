import json

import httpx
import pytest

from jobagent.cli import main
from jobagent.db import connect_db, database_counts, save_jobs
from jobagent.pipeline.fetch import ingest_boards
from jobagent.pipeline.normalize import normalize_posting
from jobagent.sources import lever
from jobagent.sources.boards import Board, load_boards
from jobagent.sources.common import PublicBoardClient, RawPosting


def _lever_job(posting, posting_id="example-1"):
    return {
        "id": posting_id,
        "text": posting["title"],
        "categories": {
            "location": posting["location"],
            "allLocations": [posting["location"], "New York, NY"],
        },
        "hostedUrl": posting["url"],
        "applyUrl": f"{posting['url']}/apply",
        "descriptionPlain": posting["raw_text"],
        "lists": [{"text": "Responsibilities", "content": "<li>Review experiment results.</li>"}],
        "additionalPlain": "Full-time.",
    }


def test_fetch_cli_normalizes_five_boards_and_is_repeatable(
    sample_data, postings, tmp_path, monkeypatch, capsys,
):
    board_config = sample_data / "companies.yaml"
    boards = load_boards(board_config)
    responses = {}
    for board, posting in zip(boards, postings, strict=True):
        if board.ats == "greenhouse":
            responses[f"/v1/boards/{board.slug}/jobs"] = {
                "jobs": [{
                    "title": posting["title"],
                    "absolute_url": f"{posting['url']}?gh_src=tracker&gh_jid=1",
                    "location": {"name": posting["location"]},
                    "content": f"&lt;p&gt;{posting['raw_text']}&lt;/p&gt;",
                    "updated_at": "2026-01-02T00:00:00Z",
                }],
            }
        elif board.ats == "lever":
            responses[f"/v0/postings/{board.slug}"] = [_lever_job(posting)]
        else:
            responses[f"/posting-api/job-board/{board.slug}"] = {
                "jobs": [
                    {
                        "title": posting["title"],
                        "applyUrl": posting["url"],
                        "location": posting["location"],
                        "descriptionPlain": posting["raw_text"],
                        "publishedAt": "2026-01-01T19:00:00-05:00",
                    },
                    {"title": "Unlisted test role", "isListed": False, "applyUrl": "https://example.com"},
                ],
            }

    def respond(request):
        assert request.method == "GET"
        assert "jobagent" in request.headers["User-Agent"]
        if request.url.host == "boards-api.greenhouse.io":
            assert request.url.params["content"] == "true"
        if request.url.host == "api.lever.co":
            assert request.url.params["mode"] == "json"
        return httpx.Response(200, json=responses[request.url.path])

    def client_factory(**kwargs):
        return real_client(transport=httpx.MockTransport(respond), **kwargs)

    real_client = httpx.Client
    monkeypatch.setattr("jobagent.pipeline.fetch.httpx.Client", client_factory)
    monkeypatch.setattr(
        "jobagent.pipeline.fetch.PublicBoardClient",
        lambda client: PublicBoardClient(client, interval_seconds=0),
    )
    args = ["--data-dir", str(tmp_path), "fetch", "--boards", str(board_config)]
    assert main(args) == 0
    assert "Total inserted 5, duplicates 0, failed boards 0" in capsys.readouterr().out
    assert main(args) == 0
    assert "Total inserted 0, duplicates 5, failed boards 0" in capsys.readouterr().out

    with connect_db(tmp_path / "agent.db", read_only=True) as connection:
        rows = connection.execute(
            "SELECT title, location, url, posted_at, raw_text FROM jobs ORDER BY id",
        ).fetchall()
    assert len(rows) == 5
    assert rows[0] == (
        postings[0]["title"],
        postings[0]["location"],
        f"{postings[0]['url']}?gh_jid=1",
        None,
        postings[0]["raw_text"],
    )
    assert rows[2][1:4] == (f"{postings[2]['location']}; New York, NY", f"{postings[2]['url']}/apply", None)
    assert "Review experiment results." in rows[2][4]
    assert rows[4][3] == "2026-01-02T00:00:00Z"


def test_dedupe_uses_url_or_normalized_company_title_and_locations(database):
    first_board = Board("Example Company", "greenhouse", "example-one")
    second_board = Board("EXAMPLE COMPANY", "lever", "example-two")
    other_board = Board("Other Company", "ashby", "example-other")
    first = RawPosting(
        "Data  Scientist",
        "https://example.com/careers?gh_jid=1&utm_source=test",
        "Original posting text.",
        ("San Francisco, CA", "New York, NY"),
    )
    same_role = RawPosting(
        "data scientist",
        "https://example.com/alternative",
        "Reposted text.",
        ("new york, ny", "san francisco, ca"),
    )
    same_url = RawPosting("Another Title", "https://example.com/careers?gh_jid=1", "Text.")
    new_role = RawPosting("Research Engineer", "https://example.com/careers?gh_jid=2", "Text.")
    jobs = [
        normalize_posting(first_board, first),
        normalize_posting(second_board, same_role),
        normalize_posting(other_board, same_url),
        normalize_posting(first_board, new_role),
    ]
    assert all(job is not None for job in jobs)
    assert save_jobs(database, jobs) == 2
    assert save_jobs(database, jobs) == 0
    assert database_counts(database)["jobs"] == 2


@pytest.mark.parametrize("response_type", ["unavailable", "invalid-json"])
def test_failed_board_preserves_other_results(sample_data, postings, tmp_path, response_type):
    boards = load_boards(sample_data / "companies.yaml")
    path = tmp_path / "agent.db"

    def respond(request):
        if request.url.host == "api.lever.co":
            return httpx.Response(200, json=[_lever_job(postings[2])])
        if response_type == "unavailable":
            return httpx.Response(503)
        return httpx.Response(200, text="not JSON")

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        results = ingest_boards(path, [boards[0], boards[2]], PublicBoardClient(client, interval_seconds=0))

    assert results[0].error
    assert results[1].error is None
    assert results[1].inserted == 1
    assert database_counts(path)["jobs"] == 1


def test_lever_pagination(sample_data, postings, monkeypatch):
    board = load_boards(sample_data / "companies.yaml")[2]
    offsets = []
    monkeypatch.setattr(lever, "_PAGE_SIZE", 2)

    def respond(request):
        offset = int(request.url.params["skip"])
        offsets.append(offset)
        end = min(offset + 2, 3)
        return httpx.Response(200, json=[_lever_job(postings[i], str(i)) for i in range(offset, end)])

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        jobs = lever.fetch(board, PublicBoardClient(client, interval_seconds=0))

    assert offsets == [0, 2]
    assert [job.title for job in jobs] == [posting["title"] for posting in postings[:3]]


def test_fetch_rejects_invalid_board_config(tmp_path, capsys):
    path = tmp_path / "companies.yaml"
    path.write_text(json.dumps({"companies": [{"name": "Example", "ats": "lever", "board": "../other"}]}))

    assert main(["--data-dir", str(tmp_path), "fetch", "--boards", str(path)]) == 1
    assert "valid board slug" in capsys.readouterr().err
    assert not (tmp_path / "agent.db").exists()
