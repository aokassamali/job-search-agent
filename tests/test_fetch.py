import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
import json
import sqlite3

import httpx
import pytest

from jobagent.cli import main
from jobagent.db import connect_db, database_counts, initialize_db, save_jobs
from jobagent.pipeline import fetch
from jobagent.pipeline.fetch import boards_for_night, ingest_boards
from jobagent.pipeline.normalize import normalize_posting
from jobagent.scheduler import Pipeline
from jobagent.sources import lever
from jobagent.sources.boards import Board, load_boards
from jobagent.sources.common import PublicBoardClient, RawPosting


def test_board_rotation_reuses_a_date_and_resumes_after_days_off(database):
    boards = [Board(name, "greenhouse", name) for name in "abcde"]
    start = date(2026, 12, 10)
    with ThreadPoolExecutor(max_workers=2) as pool:
        batches = list(pool.map(lambda _: boards_for_night(database, boards, 2, start), range(2)))
    assert batches == [boards[:2], boards[:2]]
    assert boards_for_night(database, boards, 2, start + timedelta(days=4)) == boards[2:4]
    assert boards_for_night(database, boards, 2, start + timedelta(days=9)) == [boards[0], boards[4]]
    with connect_db(database) as conn:
        assert conn.execute("SELECT COUNT(*) FROM employer_board_plan").fetchone()[0] == 6
    assert boards_for_night(database, boards, None, start) == boards


def test_upgrade_preserves_prior_scheduled_employers_and_favors_unseen_boards(database):
    day = date(2026, 12, 10)
    boards = [Board(name, "ashby", name) for name in ("a", "b", "c", "d")]
    with connect_db(database) as conn:
        conn.execute("DROP TABLE employer_board_plan")
        conn.execute("PRAGMA user_version=9")
        conn.execute("INSERT INTO runs(kind,run_date,status,counts) VALUES ('fetch',?,'succeeded',?)",
                     (day.isoformat(), json.dumps({"sources": {"ashby/a": {}, "ashby/b": {}, "himalayas/search": {}}})))
    initialize_db(database)
    assert boards_for_night(database, boards, 2, day) == boards[:2]
    assert boards_for_night(database, boards, 2, day + timedelta(days=1)) == boards[2:]


def test_default_manual_fetch_uses_the_same_board_plan_as_the_scheduler(tmp_path, sample_data, monkeypatch):
    config = tmp_path / "config.yaml"
    settings = json.loads((sample_data.parent / "config.yaml").read_text())
    settings["employer_boards"]["per_night"] = 1
    settings["hiringcafe"]["enabled"] = settings["himalayas"]["enabled"] = False
    config.write_text(json.dumps(settings))
    board_file = tmp_path / "companies.yaml"
    board_file.write_text(json.dumps({"companies": [
        {"name": name, "ats": "ashby", "board": name} for name in ("one", "two")
    ]}))
    observed = []

    def record(db, feeds):
        observed.append([feed.key for feed in feeds])
        return []

    monkeypatch.setattr("jobagent.cli.fetch_sources", record)
    monkeypatch.setattr("jobagent.scheduler.fetch_sources", record)
    assert main(["--data-dir", str(tmp_path), "fetch", "--config", str(config)]) == 0
    db = tmp_path / "agent.db"
    pipeline = Pipeline(db, config, load_boards(board_file), sample_data / "master_resume.yaml")
    with connect_db(db) as conn:
        planned, = conn.execute("SELECT run_date FROM employer_board_plan").fetchone()
    asyncio.run(pipeline.fetch({}, date.fromisoformat(planned)))
    assert main(["--data-dir", str(tmp_path), "fetch", "--config", str(config), "--boards", str(board_file)]) == 0
    assert observed == [["ashby/one"], ["ashby/one"], ["ashby/one", "ashby/two"]]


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


@pytest.mark.parametrize("response_type", ["unavailable", "invalid-json", "decode", "rejected"])
def test_failed_board_preserves_other_results(sample_data, postings, tmp_path, response_type):
    boards = load_boards(sample_data / "companies.yaml")
    path = tmp_path / "agent.db"

    def respond(request):
        if request.url.host == "api.lever.co":
            return httpx.Response(200, json=[_lever_job(postings[2])])
        if response_type == "unavailable":
            return httpx.Response(503)
        if response_type == "decode":
            raise TypeError("private row")
        if response_type == "rejected":
            return httpx.Response(200, json={"jobs": [{"title": "private row", "url": postings[0]["url"]}]})
        return httpx.Response(200, text="not JSON")

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        results = ingest_boards(path, [boards[0], boards[2]], PublicBoardClient(client, interval_seconds=0))

    assert results[0].error and "private row" not in results[0].error
    if response_type == "rejected":
        assert results[0].fetched == results[0].malformed == 1
    assert results[1].error is None
    assert results[1].inserted == 1
    assert database_counts(path)["jobs"] == 1


@pytest.mark.parametrize("pay", [{"compensationTiers": 1}, {"compensationTiers": [{"components": 1}]},
                                 {"summaryComponents": 1},
                                 {"summaryComponents": [dict(compensationType="Salary", interval="Monthly",
                                                             currencyCode="USD", minValue=1e308)]},
                                 {"summaryComponents": [dict(compensationType="Salary", interval="Year",
                                                             currencyCode="USD", minValue=10**500)]}])
def test_bad_optional_pay_keeps_job_and_later_board(database, postings, sample_data, pay):
    boards = load_boards(sample_data / "companies.yaml")
    def respond(request):
        if request.url.host == "api.ashbyhq.com":
            row = dict(title="Analyst", jobUrl=postings[0]["url"], compensation=pay)
        else:
            row = dict(title="Scientist", absolute_url=postings[1]["url"])
        return httpx.Response(200, json={"jobs": [row]})
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        results = ingest_boards(database, [boards[-1], boards[0]], PublicBoardClient(client))
    assert [(r.inserted, r.malformed, r.error) for r in results] == [(1, 0, None)] * 2
    with connect_db(database) as db:
        assert db.execute("SELECT salary_bands FROM jobs WHERE title='Analyst'").fetchone() == ("[]",)


def test_bad_rows_do_not_lose_valid_duplicates_or_hide_database_errors(database, postings, monkeypatch):
    board = Board("Example", "lever", "example")
    def respond(request):
        broken = dict(_lever_job(postings[1]), descriptionPlain="", description="&#" + "9"*5000 + ";")
        unencodable = dict(_lever_job(postings[2]), text="private \ud800 row")
        rows = [17, {"text": "private row"}, broken, unencodable, _lever_job(postings[0])]
        return httpx.Response(200, text=json.dumps(rows))
    def normalize(board, posting):
        if posting.title == "private row":
            raise ValueError(posting.title)
        return normalize_posting(board, posting)
    monkeypatch.setattr(fetch, "normalize_posting", normalize)
    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        client = PublicBoardClient(http, interval_seconds=0)
        for inserted in (1, 0):
            result, = ingest_boards(database, [board], client)
            assert result.error is None
            assert (result.fetched, result.malformed, result.inserted) == (5, 4, inserted)
            assert result.duplicates == 1 - inserted
        def fail(*args):
            raise sqlite3.OperationalError("write failed")
        monkeypatch.setattr(fetch, "save_jobs", fail)
        with pytest.raises(sqlite3.OperationalError):
            ingest_boards(database, [board], client)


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


def test_same_employer_title_and_city_can_have_different_duties(database):
    board = Board("Orchard", "greenhouse", "orchard")
    listings = [normalize_posting(board, RawPosting("Data Analyst", f"https://orchard.example/{i}",
                line, ("Seattle, WA",))) for i, line in enumerate([
                    "Estimate the water needs of apple trees.",
                    "Build a scheduling tool for delivery routes.",
                ])]
    assert save_jobs(database, listings) == 2
    assert save_jobs(database, listings) == 0


def test_html_labels_preserve_original_keys_and_legacy_rows(database):
    from dataclasses import replace
    from jobagent.pipeline.normalize import display_label
    from jobagent.pipeline.identity import posting_aliases

    board = Board("Orchard &amp; Co.", "greenhouse", "orchard")
    posting = RawPosting("Data Analyst &#x2013; Fruit &amp; Seeds", "https://boards.greenhouse.io/orchard/jobs/5678",
                         "Measure crop yields.", ("Seattle, WA",))
    clean = normalize_posting(board, posting)
    assert (clean.company, clean.title) == ("Orchard & Co.", "Data Analyst – Fruit & Seeds")
    assert json.loads(clean.dedupe_key)[:2] == [board.name.lower(), posting.title.lower()]
    assert display_label("R&D &copycat &amp;amp;") == "R&D &copycat &amp;"
    legacy = replace(clean, company=board.name, title=posting.title)
    assert posting_aliases(legacy) <= posting_aliases(clean)
    assert save_jobs(database, [legacy]) == 1
    with connect_db(database) as db:
        db.execute("""INSERT INTO job_scores(job_id,track,model,score_revision,fit,work_alignment,reason,evidence,flags)
                   VALUES(1,'da','fictional',6,8,7,'Sample','[]','[]')""")
    assert save_jobs(database, [clean]) == 0
    again = normalize_posting(board, replace(posting, url="https://boards.greenhouse.io/orchard/jobs/5679"))
    assert save_jobs(database, [again]) == 0
    with connect_db(database) as db:
        assert db.execute("SELECT company,title,dedupe_key FROM jobs").fetchall() == [
            (board.name, posting.title, legacy.dedupe_key)]
        assert db.execute("SELECT fit FROM job_scores").fetchall() == [(8,)]
