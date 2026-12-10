from dataclasses import dataclass
from pathlib import Path

import httpx

from jobagent.db import initialize_db, save_jobs
from jobagent.pipeline.normalize import normalize_posting
from jobagent.sources import ashby, greenhouse, lever
from jobagent.sources.boards import Board
from jobagent.sources.common import BoardFetchError, PublicBoardClient


_FETCHERS = {"greenhouse": greenhouse.fetch, "lever": lever.fetch, "ashby": ashby.fetch}


@dataclass(frozen=True)
class FetchResult:
    board: Board
    fetched: int = 0
    inserted: int = 0
    malformed: int = 0
    error: str | None = None

    @property
    def duplicates(self) -> int:
        return self.fetched - self.inserted - self.malformed


def fetch_boards(db_path: Path, boards: list[Board]) -> list[FetchResult]:
    with httpx.Client(timeout=15.0) as client:
        return ingest_boards(db_path, boards, PublicBoardClient(client))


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
