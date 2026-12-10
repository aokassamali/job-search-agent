from dataclasses import dataclass
from pathlib import Path

import httpx

from jobagent.db import has_hiringcafe_job, initialize_db, save_hiringcafe_job, save_jobs
from jobagent.pipeline.filters import application_effort
from jobagent.pipeline.normalize import normalize_job, normalize_posting
from jobagent.sources import ashby, greenhouse, lever
from jobagent.sources.boards import Board
from jobagent.sources.common import BoardFetchError, PublicBoardClient
from jobagent.sources.hiringcafe_mcp import HiringCafeClient, Search


_FETCHERS = {"greenhouse": greenhouse.fetch, "lever": lever.fetch, "ashby": ashby.fetch}


@dataclass(frozen=True)
class FetchResult:
    board: Board | Search
    fetched: int = 0
    inserted: int = 0
    malformed: int = 0
    error: str | None = None
    unavailable: int = 0

    @property
    def duplicates(self) -> int:
        return self.fetched - self.inserted - self.malformed - self.unavailable


def fetch_boards(db_path: Path, boards: list[Board]) -> list[FetchResult]:
    with httpx.Client(timeout=15.0) as client:
        return ingest_boards(db_path, boards, PublicBoardClient(client))


def fetch_sources(db_path: Path, sources: list[Board | Search]) -> list[FetchResult]:
    boards = [source for source in sources if isinstance(source, Board)]
    searches = [source for source in sources if isinstance(source, Search)]
    initialize_db(db_path)
    results = fetch_boards(db_path, boards) if boards else []
    if searches:
        with httpx.Client(timeout=25) as http:
            client = HiringCafeClient(http, db_path, searches[0].day)
            results.extend(ingest_search(db_path, search, client) for search in searches)
    return results


def ingest_search(db_path: Path, search: Search, client: HiringCafeClient) -> FetchResult:
    try:
        ids = client.search(search)
    except BoardFetchError as error:
        return FetchResult(search, error=str(error))
    inserted = failed = unavailable = 0
    error = None
    for external_id in ids:
        if has_hiringcafe_job(db_path, external_id):
            continue
        try:
            detail = client.details(external_id)
            if detail is None:
                unavailable += 1
                continue
            company, posting = detail
            ats, _ = application_effort(posting.url)
            job = normalize_job("hiringcafe", company, None if ats == "unknown" else ats, posting)
            if job is None:
                raise BoardFetchError("Incomplete HiringCafe posting")
            inserted += save_hiringcafe_job(db_path, external_id, job)
        except BoardFetchError as issue:
            failed += 1
            error = str(issue)
    return FetchResult(search, len(ids), inserted, failed, error, unavailable)


def ingest_boards(db_path: Path, boards: list[Board], client: PublicBoardClient) -> list[FetchResult]:
    initialize_db(db_path)
    results = []
    for board in boards:
        try:
            postings = _FETCHERS[board.ats](board, client)
        except BoardFetchError as error:
            results.append(FetchResult(board=board, error=str(error)))
            continue
        jobs = []
        for posting in postings:
            job = normalize_posting(board, posting)
            if job is not None:
                jobs.append(job)
        inserted = save_jobs(db_path, jobs)
        results.append(FetchResult(board, len(postings), inserted, len(postings) - len(jobs)))
    return results
