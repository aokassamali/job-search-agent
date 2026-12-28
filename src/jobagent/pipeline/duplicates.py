"""Recognize copies of an opening across boards without relying on company aliases."""

from collections import defaultdict
from difflib import SequenceMatcher
from functools import cached_property

from jobagent.pipeline import availability, company_sites
from jobagent.pipeline.descriptions import normalized_duties, role_description
from jobagent.pipeline.freshness import row_age
from jobagent.pipeline.locations import location_identity
from jobagent.pipeline.titles import words
from jobagent.pipeline.normalize import display_label
from jobagent.release import RELEASED


def _shingles(text):
    tokens = words(text).split()
    if len(tokens) < 3:
        return {tuple(tokens)} if tokens else set()
    return set(zip(tokens, tokens[1:], tokens[2:]))


def _similar(a, b, threshold):
    return bool(a and b and 2 * len(a & b) >= threshold * (len(a) + len(b)))


class Opening:
    def __init__(self, row):
        self.row = row

    @cached_property
    def places(self):
        return location_identity(self.row["location"])

    @cached_property
    def tokens(self):
        raw = self.row["raw_text"]
        return words(role_description(raw).strip() or raw).split()

    @cached_property
    def text(self):
        return _shingles(" ".join(self.tokens))

    @cached_property
    def duties(self):
        return _shingles(" ".join(normalized_duties(self.row["raw_text"])))

    def same_as(self, other):
        if self.places and other.places and self.places.isdisjoint(other.places):
            return False
        if not _similar(self.text, other.text, .82):
            if not min(len(self.tokens), len(other.tokens)) or max(len(self.tokens), len(other.tokens)) > 100:
                return False
            # One insertion can disrupt most triples in a short description.
            return SequenceMatcher(None, self.tokens, other.tokens, autojunk=False).ratio() >= .9
        # A long common introduction and benefits can dwarf a different set of duties.
        return not self.duties or not other.duties or _similar(self.duties, other.duties, .65)


def board_listing(source, url):
    return availability.review_board(url) or source in {
        "himalayas", "hiringcafe", "headcount", "nextplay", "freehire", "linkedin", "dice",
    }


def separate_listing(job, existing):
    """Only for weak intake keys. Stable provider IDs and URL aliases still identify one posting."""
    source, url, raw, posted, location = existing
    old = Opening(dict(raw_text=raw, location=location))
    new = Opening(dict(raw_text=job.raw_text, location=job.location))
    if not old.same_as(new):
        # Two source stubs without actual duties provide no basis to split a legacy key.
        return bool((old.duties and new.duties) or min(len(old.tokens), len(new.tokens)) >= 5)
    # Keep a better copy for selection. Never rewrite an existing score or receipt.
    return (board_listing(job.source, job.url), job.posted_at or "~") < (board_listing(source, url), posted or "~")


class Openings:
    def __init__(self, connection):
        self.titles = defaultdict(list)
        for row in connection.execute("""
            SELECT title, raw_text, location FROM jobs WHERE id IN (
                SELECT job_id FROM picks WHERE delivered_at IS NOT NULL
                UNION SELECT job_id FROM stretch_picks WHERE delivered_at IS NOT NULL
                UNION SELECT job_id FROM feedback WHERE action IN ('applied','skip')
                UNION SELECT job_id FROM application_links WHERE job_id IS NOT NULL
                UNION SELECT CAST(ref AS INTEGER) FROM older_applications
                UNION SELECT CAST(ref AS INTEGER) FROM application_events
            )"""):
            self.titles[words(display_label(row["title"]))].append(Opening(row))

    def include_released(self, connection):
        for row in connection.execute(f"""SELECT title,raw_text,location FROM jobs
                WHERE id IN (SELECT job_id FROM {RELEASED})"""):
            self.titles[words(display_label(row["title"]))].append(Opening(row))

    def add(self, row):
        related = self.titles[words(display_label(row["title"]))]
        opening = Opening(row)
        if any(opening.same_as(other) for other in related):
            return False
        related.append(opening)
        return True

    def unique(self, rows, now, zone):
        def preference(row):
            age = row_age(row, now, zone)
            board = board_listing(row["source"], row["url"])
            # Try other copies before settling for a blocked destination.
            unconfirmed = row["availability_status"] == "unverified" and availability.current_check(row, now)
            confirmed = company_sites.current(row, now) and row["site_status"] == "confirmed"
            direct = company_sites.direct(row["url"], row["company"])
            return unconfirmed and not confirmed, not direct, not confirmed, board, age.tier == 4, age.stamp, row["id"]

        return [row for row in sorted(rows, key=preference) if self.add(row)]
