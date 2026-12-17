"""Use publication time for outreach. A discovery or feed update isn't a posting date."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from jobagent.pipeline.filters import posting_timestamp


@dataclass(frozen=True)
class Freshness:
    tier: int
    stamp: float
    label: str

    @property
    def priority(self):
        # Higher values come first in the scoring queue.
        return -self.tier, self.stamp

    @property
    def outreach(self):
        return self.tier <= 2


def freshness(posted, seen, source, now, zone):
    published = posting_timestamp(posted, "")
    date_only = bool(published and len(posted) == 10)
    # Himalayas' pubDate is a feed update. A manual Open since correction
    # is a date-only value. Do not claim a precise publication hour for it.
    if date_only:
        published = published.replace(tzinfo=zone)
    if (not published or (source == "himalayas" and not date_only) or published > now):
        # Within the unconfirmed bucket preserve useful source-update ordering.
        discovered = published if published and published <= now else posting_timestamp(None, seen)
        return Freshness(4, discovered.timestamp() if discovered else 0,
                         "Posting date unconfirmed · application only")
    elapsed = now.astimezone(UTC) - published.astimezone(UTC)
    tier = next((i for i, hours in enumerate((24, 72, 168)) if elapsed <= timedelta(hours=hours)), 3)
    if date_only:
        label = f"Posted {posted} · date only"
    else:
        label = f"Posted {published.astimezone(zone):%Y-%m-%d %H:%M %Z}"
    window = ("≤24h", "≤3 days", "≤7 days", "fallback · application only")[tier]
    return Freshness(tier, published.timestamp(), f"{label} · {window}")


def row_age(row, now, zone):
    return freshness(row["posted_at"], row["first_seen_at"], row["source"], now, zone)
