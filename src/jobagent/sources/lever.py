from jobagent.pipeline.pay import annual_band, encode_bands
from jobagent.sources.boards import Board
from jobagent.sources.common import (
    BoardFetchError,
    PublicBoardClient,
    RawPosting,
    html_to_text,
    office_locations,
    posting_objects,
    remote_locations,
    text,
)


_PAGE_SIZE = 100


def fetch(board: Board, client: PublicBoardClient) -> list[RawPosting | None]:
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
        for job in page:
            try:
                postings.append(_parse(job))
            except (ValueError, TypeError, OverflowError):
                postings.append(None)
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

    if text(job.get("workplaceType")).casefold() == "remote":
        locations = remote_locations(locations, job.get("country"))

    sections = [text(job.get("descriptionPlain")) or html_to_text(text(job.get("description")))]
    lists = job.get("lists")
    if isinstance(lists, list):
        for section in lists:
            if isinstance(section, dict):
                sections.extend([text(section.get("text")), html_to_text(text(section.get("content")))])
    sections.append(text(job.get("additionalPlain")) or html_to_text(text(job.get("additional"))))

    description = "\n\n".join(section for section in sections if section)
    commitment = text(categories.get("commitment")) if isinstance(categories, dict) else ""
    salary = job.get("salaryRange")
    band = None
    if isinstance(salary, dict):
        band = annual_band(salary.get("min"), salary.get("max"), salary.get("currency"),
                           salary.get("interval"), work_schedule=commitment + "\n" + description)
    return RawPosting(
        title=text(job.get("text")),
        url=text(job.get("applyUrl")) or text(job.get("hostedUrl")),
        description=description,
        locations=office_locations(locations, job.get("workplaceType")),
        salary_bands=encode_bands([band]),
        employment_type=commitment,
        workplace_type=text(job.get("workplaceType")),
    )
