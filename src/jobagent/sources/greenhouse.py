import re

from jobagent.pipeline.pay import annual_band, base_pay_label, encode_bands
from jobagent.sources.boards import Board
from jobagent.sources.common import PublicBoardClient, RawPosting, html_to_text, posting_objects, text


def fetch(board: Board, client: PublicBoardClient) -> list[RawPosting | None]:
    url = f"https://boards-api.greenhouse.io/v1/boards/{board.slug}/jobs"
    postings = []
    for job in posting_objects(client.get_json(url, content="true", pay_transparency="true"), wrapper="jobs"):
        location = job.get("location")
        try:
            description = html_to_text(text(job.get("content")))
        except (ValueError, OverflowError):
            postings.append(None)
            continue
        try:
            pay = _pay_ranges(job.get("pay_input_ranges"), description)
        except (ValueError, OverflowError):
            pay = None
        postings.append(
            RawPosting(
                title=text(job.get("title")),
                url=text(job.get("absolute_url")),
                description=description,
                locations=(text(location.get("name")),) if isinstance(location, dict) else (),
                published_at=text(job.get("first_published")),
                salary_bands=pay,
            )
        )
    return postings


def _pay_ranges(ranges, description: str) -> str | None:
    bands = []
    for item in ranges if isinstance(ranges, list) else ():
        if not isinstance(item, dict):
            continue
        title = base_pay_label(text(item.get("title")))
        context = (title + " " + html_to_text(text(item.get("blurb")))).casefold()
        if re.search(r"\b(?:on.target|ote|total (?:cash )?compensation|bonus(?:es)?|equity|commissions?)\b", title, re.I):
            continue
        if (re.search(r"\b(?:on[- ]target earnings|ote|total (?:cash )?compensation)\b", context)
                and not re.search(r"\bbase (?:salary|pay|wage|compensation)\b", context)):
            continue
        low, high = (item.get(k) for k in ("min_cents", "max_cents"))
        low = low / 100 if type(low) in (int, float) else None
        high = high / 100 if type(high) in (int, float) else None
        # Pay periods in an employer's benefits policy may apply to other employees.
        hourly = r"\bhourly\b|\bper hour\b|/hr\b"
        if re.search(hourly, title, re.I) or re.search(r"\bhourly (?:base )?(?:pay|rate|wage)\b|\bpaid per hour\b", context):
            period = "hour"
        elif "monthly" in title.casefold() or re.search(r"\bmonthly (?:base )?(?:pay|salary|rate)\b", context):
            period = "month"
        elif max(low or 0, high or 0) >= 10000 or re.search(r"\b(?:annual|yearly) (?:base )?(?:pay|salary)\b", context):
            period = "year"
        elif re.search(hourly, context) and max(low or 0, high or 0) < 1000:
            period = "hour"
        else:
            continue
        bands.append(annual_band(low, high, item.get("currency_type"), period, title, work_schedule=description))
    return encode_bands(bands)
