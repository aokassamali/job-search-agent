from jobagent.sources.boards import Board
from jobagent.sources.common import PublicBoardClient, RawPosting, html_to_text, posting_objects, text


def fetch(board: Board, client: PublicBoardClient) -> list[RawPosting]:
    url = f"https://api.ashbyhq.com/posting-api/job-board/{board.slug}"
    postings = []
    for job in posting_objects(client.get_json(url), wrapper="jobs"):
        if job.get("isListed") is False:
            continue
        locations = [text(job.get("location"))]
        secondary = job.get("secondaryLocations")
        if isinstance(secondary, list):
            locations.extend(text(item.get("location")) for item in secondary if isinstance(item, dict))
        postings.append(
            RawPosting(
                title=text(job.get("title")),
                url=text(job.get("applyUrl")) or text(job.get("jobUrl")),
                description=text(job.get("descriptionPlain")) or html_to_text(text(job.get("descriptionHtml"))),
                locations=tuple(locations),
                published_at=text(job.get("publishedAt")),
            )
        )
    return postings
