from jobagent.sources.boards import Board
from jobagent.sources.common import PublicBoardClient, RawPosting, html_to_text, posting_objects, text


def fetch(board: Board, client: PublicBoardClient) -> list[RawPosting]:
    url = f"https://boards-api.greenhouse.io/v1/boards/{board.slug}/jobs"
    postings = []
    for job in posting_objects(client.get_json(url, content="true"), wrapper="jobs"):
        location = job.get("location")
        postings.append(
            RawPosting(
                title=text(job.get("title")),
                url=text(job.get("absolute_url")),
                description=html_to_text(text(job.get("content"))),
                locations=(text(location.get("name")),) if isinstance(location, dict) else (),
                published_at=text(job.get("first_published")),
            )
        )
    return postings
