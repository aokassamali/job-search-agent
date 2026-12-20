import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from jobagent.db import connect_db
from jobagent.discord_bot import JobAgentBot, ReviewActions, deliver_reviews
from jobagent.pipeline import availability as av, reviews
from jobagent.review_reader import posting_pages
from test_discord_bot import BOT_ID, SETTINGS, FakeChannel, FakeInteraction, _click
from test_reviews import NOW, add, config


PROBE = av.probe
TITLE = "Data Analyst"
FREEHIRE = "https://freehire.me/api/v1/go/data-analyst-acme"
DICE = "https://www.dice.com/job-detail/123"
HIMALAYAS = "https://himalayas.app/companies/acme/jobs/data-analyst"
ATS = "https://jobs.lever.co/acme/01234567-1234-5678-abcd-123456789012"
EMPLOYER = "https://careers.acme.example/jobs/713"
LIVE = ("<h1>Data Analyst</h1><p>Responsibilities include analyzing customer behavior and designing "
        "experiments with our product team. Requirements include hands-on experience with statistics.</p>"
        "<button>Apply now</button>")
SETUP = replace(SETTINGS, review_channel_id=109)


def lookup(url, routes):
    calls = []
    def serve(target):
        calls.append(target)
        return routes[target]
    result = PROBE(url, TITLE, NOW.timestamp(), fetch=serve, review_company="acme")
    return result, calls


def test_actual_detail_page_checked_through_freehire_and_dice():
    listing = f'<h1>Data Analyst</h1><a href="{ATS}/apply?utm_source=dice">Apply on company site</a>'
    result, calls = lookup(FREEHIRE, {FREEHIRE: (302, {"location": DICE}, ""),
        DICE: (200, {}, listing), ATS: (200, {}, LIVE)})
    assert result.status == "active" and result.destination == ATS
    assert calls == [FREEHIRE, DICE, ATS]


@pytest.mark.parametrize("destination", [
    "https://www.dice.com/", "https://www.dice.com/jobs?q=analyst", "https://himalayas.app/",
    "https://careers.acme.example/careers/", "https://careers.acme.example/en-US/jobs",
    "https://careers.acme.example/login", "https://careers.acme.example/jobs/123?token=private",
    "https://127.0.0.1/jobs/123", "http://acme.example/jobs/123", DICE,
])
def test_homepage_private_and_loop_redirects_never_surface(destination):
    result, calls = lookup(DICE, {DICE: (302, {"location": destination}, "")})
    assert result.status == "unverified" and calls == [DICE]


@pytest.mark.parametrize("url,status,body,verdict", [
    (DICE, 200, LIVE, "unverified"),
    (DICE, 200, LIVE + '<a href="/a">Apply</a><a href="/b">Apply</a>', "unverified"),
    (EMPLOYER, 200, LIVE, "active"),
    (EMPLOYER, 200, LIVE.replace(TITLE, "Product Analyst"), "unverified"),
    (EMPLOYER, 200, LIVE + '<script type="application/ld+json">{"@type":"JobPosting","title":"Data Analyst",'
     '"hiringOrganization":{"name":"Other Company"}}</script>', "unverified"),
    (ATS.replace("/acme/", "/other/"), 200, LIVE, "unverified"),
    (ATS, 200, LIVE + "<p>This position is no longer available</p>", "closed"),
    (ATS, 200, "<h1>Data Analyst</h1>", "unverified"),
    (ATS, 200, "<h1>Data Analyst</h1><button>Apply</button>", "unverified"),
    (ATS, 404, "", "closed"), (ATS, 403, "", "unverified"), (ATS, 429, "", "unverified"),
])
def test_public_page_requires_the_employer_title_and_active_job(url, status, body, verdict):
    result, _ = lookup(url, {url: (status, {}, body)})
    assert result.status == verdict


def test_review_reuses_independent_link_without_touching_production(database, add, config, monkeypatch):
    add(1, title=TITLE, company="Acme Inc.", url=HIMALAYAS)
    item, = reviews.batch(database, config, now=NOW)
    calls = []
    def serve(client, url):
        calls.append(url)
        return 200, {}, LIVE
    monkeypatch.setattr(av, "probe", PROBE)
    monkeypatch.setattr(av, "_get", serve)
    assert reviews.employer_page(database, item) is None and not calls
    add(2, title=TITLE, company="Other")
    with connect_db(database) as db:
        db.execute("INSERT INTO job_aliases VALUES (?,1)", ("tracker:" + ATS[8:],))
        original = db.execute("SELECT * FROM blind_reviews").fetchone()
        db.execute("INSERT INTO job_aliases VALUES ('tracker:other.example/jobs/456',2)")
    assert reviews.employer_page(database, item).destination == ATS and calls == [ATS]
    with connect_db(database) as db:
        assert db.execute("SELECT * FROM blind_reviews").fetchone() == original
        assert db.execute("SELECT url FROM jobs WHERE id=1").fetchone() == (HIMALAYAS,)
        for table in ("job_availability", "feedback", "picks", "job_scores", "runs"):
            assert not db.execute(f"SELECT * FROM {table}").fetchall()


def test_jump_find_and_rate_on_long_private_copy(database, add, config, monkeypatch):
    raw = ("About us\n" + "We make products. " * 300 + "\nWhat you'll do\n"
           "• Design experiments.\n• Build dashboards.\nMinimum qualifications\n"
           "• Experience with Python.\n• Knowledge of SQL.\nPreferred skills\n"
           "Familiarity with forecasting.\nBenefits\nDental insurance.")
    add(1, title=TITLE, raw=raw, url=HIMALAYAS)
    batch = reviews.batch(database, config, now=NOW)
    monkeypatch.setattr(reviews, "employer_page", lambda *_: pytest.fail("Unrequested network check"))

    async def run():
        channel = FakeChannel()
        channel.id = 109
        await deliver_reviews(channel, database, SETUP, batch, BOT_ID)
        msg, = channel.posts
        assert not msg.embeds[0].url and "Himalayas" in msg.embeds[0].description
        assert "**Work**" in msg.embeds[0].description and "**Qualifications**" in msg.embeds[0].description
        assert "We make products" not in msg.embeds[0].description
        click = FakeInteraction(1, msg, channel_id=109)
        click.edit_message = AsyncMock()
        await _click(msg.view, "Full posting", click)
        reader = click.view
        assert click.deferred and reader.to_components() and "Saved posting" in click.embed.footer.text
        assert len(reader.pages) == 2
        assert all(len(p.encode("utf-16-le")) <= 7600 for p in reader.pages)
        for label, snippet in (("Qualifications", "**Minimum qualifications**\n• Experience with Python."),
                               ("Preferred", "Familiarity with forecasting."), ("Work", "• Build dashboards.")):
            await _click(reader, label, click)
            assert snippet in click.edit_message.await_args.kwargs["embed"].description
            assert "Dental insurance" not in click.edit_message.await_args.kwargs["embed"].description
        await _click(reader, "Find", click)
        assert not await click.modal.interaction_check(FakeInteraction(2, msg, user_id=45, channel_id=109))
        click.modal.term._value = "dental"
        await click.modal.on_submit(click)
        assert "**Dental** insurance" in click.edit_message.await_args.kwargs["embed"].description
        assert reader.tab == "All"
        await _click(reader, "Rate", click)
        assert click.modal.job_id == 1 and click.modal.card is msg
        assert reviews.by_message(database, msg.id).raw_text == raw
    asyncio.run(run())


def test_short_post_and_unstructured_copy_are_readable_and_bounded():
    pages, _ = posting_pages("Requirements: Experience with Python. Preferred skills: Knowledge of SQL.")
    assert len(pages) == 1 and "**Requirements**" in pages[0] and "\n• Knowledge of SQL." in pages[0]
    pages, _ = posting_pages("Read these duties. " * 300 + "😀" * 5000 + " End of text.")
    assert "\n\n" in pages[0] and pages[-1].endswith("End of text.")
    assert all(len(p.encode("utf-16-le")) <= 7600 for p in pages)
    assert "".join(pages).count("😀") == 5000


@pytest.mark.parametrize("status", ["active", "closed", "unverified", "timeout"])
def test_live_button_acknowledges_before_lookup_and_always_returns_saved_text(
        database, add, config, monkeypatch, status):
    add(1, title=TITLE, raw="Responsibilities\nAnalyze growth.", url=FREEHIRE)
    item, = reviews.batch(database, config, now=NOW)
    calls = []

    async def run():
        channel = FakeChannel()
        channel.id = 109
        await deliver_reviews(channel, database, SETUP, [item], BOT_ID)
        msg, = channel.posts
        click = FakeInteraction(1, msg, channel_id=109)
        click.client = SimpleNamespace(_review_links={})
        def check(path, example):
            assert click.deferred
            calls.append(example.job_id)
            if status == "timeout":
                raise TimeoutError
            return av.Availability(status, "fixture", EMPLOYER)
        monkeypatch.setattr(reviews, "employer_page", check)
        for denied in (FakeInteraction(2, msg), FakeInteraction(3, msg, user_id=77, channel_id=109)):
            await _click(msg.view, "Check live link", denied)
            assert not calls and "owner" in denied.reply
        await _click(msg.view, "Check live link", click)
        assert click.deferred and "Analyze growth." in click.embed.description
        assert [b.url for b in click.view.children if b.url] == ([EMPLOYER] if status == "active" else [])
        assert ("appears closed" in click.embed.description) == (status == "closed")
        second = FakeInteraction(4, msg, channel_id=109)
        second.client = click.client
        await _click(msg.view, "Check live link", second)
        assert calls == [1] and not reviews.answer(database, 1)
    asyncio.run(run())


def test_legacy_feed_link_is_removed_in_place_with_or_without_receipt(database, add, config):
    for i in (1, 2):
        add(i, title=f"Data Analyst {i}", url=DICE + str(i))
    batch = reviews.batch(database, config, now=NOW)

    async def run():
        channel = FakeChannel()
        channel.id = 109
        await deliver_reviews(channel, database, SETUP, batch, BOT_ID)
        for msg, item in zip(channel.posts, batch):
            msg.embeds[0].url = item.url
            msg.view.remove_item(msg.view.live)
        with connect_db(database) as db:
            db.execute("UPDATE blind_reviews SET discord_message_id=NULL WHERE job_id=?", (batch[0].job_id,))
        channel.nonces.clear()
        assert await deliver_reviews(channel, database, SETUP, reviews.batch(database, config, now=NOW), BOT_ID) == 0
        async with JobAgentBot(database, SETUP) as bot:
            bot._connection.user = SimpleNamespace(id=BOT_ID)
            bot.text_channel = AsyncMock(return_value=channel)
            await bot.sync_review_cards()
        assert len(channel.posts) == 2 and all(m.edits == 1 and not m.embeds[0].url for m in channel.posts)
        assert all(isinstance(m.view, ReviewActions) and m.view.live in m.view.children for m in channel.posts)
    asyncio.run(run())
