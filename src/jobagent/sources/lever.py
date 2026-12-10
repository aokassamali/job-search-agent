from jobagent.sources.boards import Board
from jobagent.sources.common import (
    BoardFetchError,
    PublicBoardClient,
    RawPosting,
    html_to_text,
    posting_objects,
    text,
)


_PAGE_SIZE = 100


def fetch(board: Board, client: PublicBoardClient) -> list[RawPosting]:
    url = f"https://api.lever.co/v0/postings/{board.slug}"
    postings = []
    seen_pages = set()
    offset = 0
    while True:
        page = posting_objects(
            client.get_json(url, mode="json", limit=_PAGE_SIZE, skip=offset),
        )
        page_ids = tuple(text(job.get("id") or job.get("hostedUrl")) for job in page)
        if page_ids in seen_pages:
            raise BoardFetchError("Lever returned a repeated page")
        seen_pages.add(page_ids)
        postings.extend(_parse(job) for job in page)
        if len(page) < _PAGE_SIZE:
            return postings
        offset += len(page)


def _parse(job: dict) -> RawPosting:
    categories = job.get("categories")
    locations = ()
    if isinstance(categories, dict):
        all_locations = categories.get("allLocations")
        extra_locations = tuple(map(text, all_locations)) if isinstance(all_locations, list) else ()
        locations = (text(categories.get("location")), *extra_locations)

    sections = [text(job.get("descriptionPlain")) or html_to_text(text(job.get("description")))]
    lists = job.get("lists")
    if isinstance(lists, list):
        for section in lists:
            if isinstance(section, dict):
                sections.extend([text(section.get("text")), html_to_text(text(section.get("content")))])
    sections.append(text(job.get("additionalPlain")) or html_to_text(text(job.get("additional"))))

    return RawPosting(
        title=text(job.get("text")),
        url=text(job.get("applyUrl")) or text(job.get("hostedUrl")),
        description="\n\n".join(section for section in sections if section),
        locations=locations,
    )
