import asyncio
from dataclasses import replace
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from jobagent.db import connect_db, initialize_db, SCHEMA_VERSION
from jobagent.pipeline import annotations as checks, reviews
from jobagent.discord_bot import JobAgentBot, ReviewActions, RequirementPanel
from test_reviews import NOW, add, config
from test_discord_bot import FakeInteraction, FakeMessage, SETTINGS, _click


POST = """Responsibilities
Design product experiments to measure growth.
Analyze weekly trends for market {}.
Requirements
Three years of experience building demand forecasts.
Master's degree in operations research required.
Preferred qualifications
Strong leadership skills.
Experience with statistical modeling in Python."""


class CheckClick(FakeInteraction):
    """Each private panel click acknowledges an update to the same message."""

    def __init__(self):
        super().__init__(42, FakeMessage(999, None), channel_id=109)
        self.extras = {}

    async def defer(self):
        assert not self.deferred
        self.deferred = True


def test_annotation_pace_exact_quotes_skip_replacement_and_extension(database, add, config):
    for i in range(1, 72):
        add(i, raw=POST.format(i))
    seen = []
    for _ in range(12):
        batch = [r for r in reviews.batch(database, config, now=NOW) if not r.done]
        assert len(batch) == 5
        for r in batch:
            reviews.record(database, r.job_id, 8, 6)
            got = []
            while c := checks.panel(database, r.job_id):
                assert c["requirement"] in r.raw_text and "leadership" not in c["requirement"]
                verdict = "skip" if not seen else checks.ANSWERS[len(got)]
                checks.answer(database, c, verdict)
                got.append(c["kind"])
            if got:
                assert got == ["required", "required", "preferred"]
                seen.append(r.job_id)
    assert len(seen) == 19
    assert "18/120 jobs with 2+ labels · 54 judgments" in " ".join(reviews.summary(database))
    assert not any(not r.done for r in reviews.batch(database, config, now=NOW))
    assert reviews.extend(database, batch[0].day)
    assert sum(not r.done for r in reviews.batch(database, config, now=NOW)) == 5
    assert not reviews.extend(database, "2000-01-01")


def test_migrate_v21_preserves_card_and_prevents_stale_or_exposed_updates(database, add, config):
    add(1, raw=POST.format(1))
    reviews.batch(database, config, now=NOW)
    reviews.link(database, 1, 910)
    with connect_db(database) as db:
        db.executescript("DROP TABLE review_checks; DROP TABLE review_extensions; PRAGMA user_version=21;")
    initialize_db(database)
    assert reviews.by_message(database, 910).job_id == 1
    with pytest.raises(ValueError, match="Rate this"):
        checks.panel(database, 1, manual=True)
    reviews.record(database, 1, 9, 7)
    first = checks.panel(database, 1)
    checks.answer(database, first, "partial")
    with pytest.raises(ValueError, match="Already"):
        checks.answer(database, first, "supported")
    second = checks.panel(database, 1)
    assert second["position"] == 2
    with connect_db(database) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        db.execute("INSERT INTO card_ratings VALUES (1,8,8,'then',9,8)")
    with pytest.raises(ValueError, match="no longer blind"):
        checks.answer(database, second, "missing")
    with connect_db(database) as db:
        assert db.execute("SELECT count(*) FROM review_checks WHERE answer='partial'").fetchone()[0] == 1


def test_discord_private_checks_buttons_resume_and_link(database, add, config, sample_data):
    add(1, raw=POST.format(1))
    reviews.batch(database, config, now=NOW)
    reviews.link(database, 1, 910)
    settings = replace(SETTINGS, review_channel_id=109)
    profile = database.parent/"master_resume.yaml"
    profile.write_bytes((sample_data/"master_resume.yaml").read_bytes())

    async def run():
        message = FakeMessage(910, None)
        view = ReviewActions(database, settings)
        owner = FakeInteraction(33, message, channel_id=109)
        await _click(view, "Rate", owner)
        owner.modal.work._value, owner.modal.fit._value = "8", "6"
        await owner.modal.on_submit(owner)
        assert "1/3" in owner.reply and "forecast" in owner.reply
        assert "example-exp" not in owner.reply and "monitoring report" not in owner.reply
        panel = owner.view
        assert isinstance(panel, RequirementPanel)
        assert not await panel.interaction_check(FakeInteraction(4, message, user_id=77, channel_id=109))
        assert not await panel.interaction_check(FakeInteraction(5, message))
        partial = CheckClick()
        await _click(panel, "Partial", partial)
        assert partial.view.check["position"] == 2
        recovered = FakeInteraction(34, message, channel_id=109)
        await _click(ReviewActions(database, settings), "Pending checks", recovered)
        assert recovered.view.check["position"] == 2
        reopened = FakeInteraction(35, message, channel_id=109)
        await _click(ReviewActions(database, settings), "Requirements", reopened)
        assert reopened.deferred and reopened.view.check["position"] == 2
        missing, show, link, supported = (CheckClick() for _ in range(4))
        await _click(reopened.view, "Missing", missing)
        await _click(missing.view, "Show résumé excerpts", show)
        chooser = show.view
        assert len(chooser.picker.options) == 2 and chooser.to_components()
        chooser.picker._values = [chooser.picker.options[0].value]
        assert await chooser.interaction_check(link)
        await chooser.picker.callback(link)
        await _click(link.view, "Supported", supported)
        assert "Checks saved" in supported.reply
        assert checks.panel(database, 1) is None
        assert checks.pending(database) is None
        with connect_db(database) as db:
            assert db.execute("SELECT work,fit FROM blind_reviews").fetchone() == (8,6)
            assert db.execute("SELECT answer FROM review_checks ORDER BY position").fetchall() == [
                ("partial",), ("missing",), ("supported",)]
            assert db.execute("SELECT count(fact_hash) FROM review_checks").fetchone() == (1,)
            for table in ("feedback", "job_scores", "picks"):
                assert db.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)
            with pytest.raises(ValueError, match="changed evidence"):
                list(checks.frozen(db, 1, POST.format(1), {"x": "Another fact"}))
        assert checks.panel(database, 1, manual=True)["answer"] == "partial"
    asyncio.run(run())


@pytest.mark.parametrize("label", ["Supported", "Partial", "Missing", "Skip", "Bad line"])
def test_acknowledge_before_requirement_write_and_preserve_first_click(database, add, config, monkeypatch, label):
    add(1, raw=POST.format(1))
    reviews.batch(database, config, now=NOW)
    reviews.record(database, 1, 9, 6)
    original = checks.pending(database)
    answer = checks.answer

    async def run():
        owner = CheckClick()
        started, release = asyncio.Event(), asyncio.Event()
        to_thread = asyncio.to_thread

        async def wait_for_storage(func, *args, **kwargs):
            if func is answer:
                started.set()
                await release.wait()
            return await to_thread(func, *args, **kwargs)

        settings = replace(SETTINGS, review_channel_id=109)
        panel = RequirementPanel(database, settings, original)
        monkeypatch.setattr(asyncio, "to_thread", wait_for_storage)
        task = asyncio.create_task(_click(panel, label, owner))
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            assert owner.deferred and owner.reply is None
            assert checks.pending(database) == original
        finally:
            release.set()
            await task
        assert owner.view.check["requirement"] != original["requirement"]
        retry = CheckClick()
        await _click(RequirementPanel(database, settings, original), "Missing", retry)
        assert "Already updated" in retry.reply
        assert checks.pending(database) == owner.view.check
        assert reviews.answer(database, 1) == (9, 6, "")
        if label != "Bad line":
            saved = checks.panel(database, 1, position=1)
            assert saved["answer"] == label.lower() and saved["revision"] == 1

    asyncio.run(run())


@pytest.mark.parametrize("button", ["Requirements", "Pending checks"])
def test_reopen_acknowledges_before_lookup_and_handles_busy_storage(database, add, config, monkeypatch, button):
    add(1, raw=POST.format(1))
    reviews.batch(database, config, now=NOW)
    reviews.link(database, 1, 910)
    reviews.record(database, 1, 9, 6)
    settings = replace(SETTINGS, review_channel_id=109)
    message = FakeMessage(910, None)

    async def run():
        view = ReviewActions(database, settings)
        owner = FakeInteraction(45, message, channel_id=109)
        calls = []

        def busy(*args):
            assert owner.deferred
            calls.append(args)
            raise sqlite3.OperationalError("private database path")

        with monkeypatch.context() as patch:
            patch.setattr(reviews, "by_message", busy)
            other = FakeInteraction(46, message, channel_id=109, user_id=77)
            await _click(view, button, other)
            assert not other.deferred and not calls
            await _click(view, button, owner)
        assert len(calls) == 1 and "retry" in owner.reply and "private database" not in owner.reply
        retry = FakeInteraction(47, message, channel_id=109)
        await _click(view, button, retry)
        assert retry.deferred and retry.view.check == checks.pending(database)
        with monkeypatch.context() as patch:
            patch.setattr(checks, "answer", busy)
            click = CheckClick()
            await _click(retry.view, "Supported", click)
            assert click.deferred and "Pending checks" in click.reply
            assert "private database" not in click.reply
        assert checks.pending(database) == retry.view.check
        assert reviews.answer(database, 1) == (9, 6, "")

    asyncio.run(run())


def test_expired_private_panel_gives_recovery_without_answering_or_racing_live_click(database, add, config):
    add(1, raw=POST.format(1))
    reviews.batch(database, config, now=NOW)
    reviews.record(database, 1, 9, 6)
    original = checks.pending(database)
    settings = replace(SETTINGS, review_channel_id=109)

    async def run():
        async with JobAgentBot(database, settings) as bot:
            panel = RequirementPanel(database, settings, original)
            bot._connection.user = SimpleNamespace(id=103)

            def press():
                click = CheckClick()
                click.type = discord.InteractionType.component
                click.message = SimpleNamespace(author=SimpleNamespace(id=103), flags=SimpleNamespace(ephemeral=True),
                                                components=[SimpleNamespace(children=[b for b in panel.children if b.row == 0])])
                click.is_done = lambda: click.deferred
                click.send_message = AsyncMock()
                return click

            old = press()
            await bot.on_interaction(old)
            assert "Pending checks" in old.send_message.await_args.args[0]
            assert old.send_message.await_args.kwargs["ephemeral"]
            # An expired button never applies its verdict, even if a callback arrives late.
            await _click(panel, "Missing", old)
            assert not old.deferred and checks.pending(database) == original
            stranger, wrong, public, other_bot, other_view = (press() for _ in range(5))
            stranger.user.id = 999
            wrong.channel_id = 999
            public.message.flags.ephemeral = False
            other_bot.message.author.id = 999
            other_view.message.components = [SimpleNamespace(children=ReviewActions(database, settings).children)]
            for ignored in (stranger, wrong, public, other_bot, other_view):
                await bot.on_interaction(ignored)
                ignored.send_message.assert_not_awaited()

            live = press()
            release = asyncio.Event()

            async def slow_ack():
                await release.wait()
                live.deferred = True

            live.defer = slow_ack
            fallback = asyncio.create_task(bot.on_interaction(live))
            routed = asyncio.create_task(_click(panel, "Supported", live))
            await fallback
            release.set()
            await routed
            live.send_message.assert_not_awaited()
            assert live.deferred and checks.panel(database, 1, position=1)["answer"] == "supported"
    asyncio.run(run())


def test_check_navigation_and_unavailable_resume_keep_the_current_question(database, add, config):
    add(1, raw=POST.format(1))
    reviews.batch(database, config, now=NOW)
    reviews.record(database, 1, 8, 6)
    settings = replace(SETTINGS, review_channel_id=109)
    first = checks.pending(database)

    async def run():
        show, answer, back = CheckClick(), CheckClick(), CheckClick()
        await _click(RequirementPanel(database, settings, first), "Show résumé excerpts", show)
        assert "without linking" in show.reply and show.view.check == first
        await _click(show.view, "Partial", answer)
        assert answer.view.check["position"] == 2
        await _click(answer.view, "Back", back)
        assert back.view.check["position"] == 1 and "saved partial" in back.reply
        assert checks.pending(database)["position"] == 2

    asyncio.run(run())


def test_long_resume_menu_is_bounded_and_no_silent_wrong_fact(database, add, config):
    add(1, raw=POST.format(1))
    reviews.batch(database, config, now=NOW)
    reviews.record(database, 1, 7, 5)
    check = checks.panel(database, 1)
    profile = database.parent/"master_resume.yaml"
    profile.write_text(json.dumps({"bullets": [{"id": f"b{i}", "text": f"Experiment {i}"} for i in range(40)]}))
    options = checks.options(database, check["requirement"])
    async def run():
        view = RequirementPanel(database, SETTINGS, check, options=options)
        assert len(view.picker.options) == 25 and not view.more.disabled
        assert len(view.redraw(page=1).picker.options) == 15
    asyncio.run(run())
    profile.write_text(json.dumps({"bullets": [{"id": "b0", "text": "Changed!"}]}))
    with pytest.raises(ValueError, match="no longer matches"):
        checks.answer(database, check, "supported", options[0][0])
    assert checks.panel(database, 1) == check


# Synthetic regression case. Some feeds put the entire ad under one heading.
TITLE = "Lead Data Scientist"
PAY = "The pay range is $140,000 to $215,000."
PERKS = "We offer comprehensive health benefits, dental coverage and paid time off."
SKILL = "Experience with demand forecasting and mathematical optimization."
TENURE = "4+ years of experience building statistical models."
TASK = "Lead experiments to estimate incremental demand and quantify uncertainty."
NOISE = "\n".join(("Required qualifications:", TITLE, PAY, PERKS))
MIXED = f"{NOISE}\nBenefits\nMedical coverage.\nAbout you:\n• {SKILL}\n• {TENURE}\nWhat you'll do:\n• {TASK}"


@pytest.mark.parametrize("text", [MIXED, " ".join(MIXED.split()), MIXED.replace("• ", "* ")])
def test_no_title_pay_or_benefits_even_when_qualifications_come_last(text):
    chosen = checks.questions(text, TITLE)
    assert chosen == [(TENURE, "required"), (SKILL, "required")]
    assert all(line in text for line, _ in chosen)


@pytest.mark.parametrize("heading,bonus", [
    ("**Required Qualifications:**", "**Preferred Qualifications:**"),
    ("Education & Experience", "Nice to have"),
    ("What you’ll bring", "Bonus points if you"),
    ("Basic Qualifications", "Preferred Skills"),
])
def test_only_section_backed_requirements_and_preferences(heading, bonus):
    preferred = "Familiarity with distributed model training."
    text = "\n".join(("Responsibilities", "Experience with deployment.", TASK, heading, SKILL, TENURE, TASK,
                     bonus, preferred, "Job duties", "Proficiency in Python.", "Benefits", "Experience with Java."))
    assert checks.questions(text, TITLE) == [
        (TENURE, "required"), (SKILL, "required"), (preferred, "preferred")]


def test_flattened_sections_preferred_and_no_duty_padding():
    text = ("Responsibilities: Experience with reporting. Qualifications: Experience in Python. "
            "Experience with Go preferred. Preferred qualifications: Proficiency in statistics. "
            "What you'll do: Experience in pricing. Benefits: Experience with databases.")
    assert dict(checks.questions(text)) == {
        "Experience in Python.": "required", "Experience with Go preferred.": "preferred",
        "Proficiency in statistics.": "preferred"}
    assert checks.questions("Qualifications\n" + SKILL + "\nResponsibilities\n" + TASK) == [(SKILL, "required")]


def test_upgrade_v23_preserves_answers_and_keeps_duties_out_of_new_training(database, add, config):
    for key in (1, 2):
        add(key, raw=POST.format(key))
    reviews.batch(database, config, now=NOW)
    fact = checks.signature("Evidence")
    first = "Three years of experience building demand forecasts."
    duty = "Design product experiments to measure growth."
    with connect_db(database) as db:
        db.executescript("""
            DROP TABLE review_checks;
            CREATE TABLE review_checks (
                job_id INTEGER, position INTEGER, requirement TEXT, kind TEXT CHECK(kind IN ('required','duty')),
                answer TEXT, fact_hash TEXT, revision INTEGER, answered_at TEXT, PRIMARY KEY(job_id,position));
            PRAGMA user_version=23;
            UPDATE blind_reviews SET work=8,fit=7,rated_at='before',independent=1;
        """)
        for key in (1, 2):
            db.execute("INSERT INTO review_checks VALUES (?,1,?,'required','supported',?,1,'before')",
                       (key, first, fact))
            db.execute("INSERT INTO review_checks VALUES (?,2,?,'duty',?,NULL,0,?)",
                       (key, duty, "partial" if key == 1 else None, "before" if key == 1 else None))
        before = db.execute("SELECT * FROM blind_reviews ORDER BY job_id").fetchall()
        assert [q["quote"] for q in checks.frozen(db, 1, POST.format(1), {"a": "Evidence"})] == [first]
    stale = checks.pending(database)
    initialize_db(database)
    initialize_db(database)
    with connect_db(database) as db:
        assert db.execute("SELECT * FROM blind_reviews ORDER BY job_id").fetchall() == before
        assert db.execute("""SELECT requirement,answer,answered_at FROM retired_review_checks
            ORDER BY job_id""").fetchall() == [(duty,"partial","before"), (duty,None,None)]
        assert db.execute("SELECT fact_hash FROM review_checks WHERE job_id=1").fetchall() == [(fact,)]
        assert [q["quote"] for q in checks.frozen(db, 1, POST.format(1), {"a": "Evidence"})] == [first]
    assert checks.panel(database, 1) is None
    replacement = checks.pending(database)
    assert replacement["job_id"] == 2 and replacement["kind"] == "required"
    assert replacement["answer"] is None and replacement["requirement"] != duty
    with pytest.raises(ValueError, match="Already updated"):
        checks.answer(database, stale, "missing")


def test_no_padding_with_duties_or_unheaded_qualifications(database, add, config):
    assert checks.questions(NOISE) == []
    assert checks.questions("Lead Applied Data Scientist, Decision Intelligence") == []
    assert checks.questions("Lead Platform Services for Operations", "Lead Platform Services for Operations") == []
    assert checks.questions("Requirements\nJoin our amazing team.\nFull time.\nApply now.\n"
                            "Salary depends on your experience with analytics.\n"
                            "Build a career with a company that cares about you.\nApply for the position.\n"
                            "Apply online via our career portal.\nYou must have authorization to work in the US.\n"
                            "Enjoy employee discounts and paid parental leave.") == []
    assert not checks.questions("Apply mathematical optimization to pricing models.")
    duty = "Analyze employee benefits utilization and compensation trends with SQL."
    assert not checks.questions(NOISE + "\n" + duty)
    assert not checks.questions(TENURE + "\n" + SKILL)
    assert not checks.questions("Responsibilities\n" + TENURE + "\n" + SKILL)
    add(1, title=TITLE, raw=NOISE)
    reviews.batch(database, config, now=NOW)
    reviews.record(database, 1, 8, 5)
    assert checks.pending(database) is None
    with pytest.raises(ValueError, match="No clear"):
        checks.panel(database, 1, manual=True)
    assert "1 total" in " ".join(reviews.summary(database))


def test_upgrade_quarantines_answers_and_replaces_only_invalid_lines(database, add, config, sample_data):
    from jobagent.pipeline import pilot, experiment
    from jobagent.pipeline.triage import load_profile

    profile = sample_data/"master_resume.yaml"
    facts = load_profile(profile).facts
    fact = checks.signature(next(iter(facts.values())))
    for i in range(1, 5):
        add(i, title=TITLE, raw=(MIXED if i != 3 else NOISE) + f"\nOffice {i}")
    reviews.batch(database, config, now=NOW)
    with connect_db(database) as db:
        db.executescript("DROP TABLE retired_review_checks; PRAGMA user_version=22;")
        db.execute("UPDATE blind_reviews SET work=9,fit=5,rated_at='yesterday',independent=1,note='prior'")
        before = db.execute("SELECT * FROM blind_reviews ORDER BY job_id").fetchall()
        for key in range(1, 5):
            db.executemany("""INSERT INTO review_checks(job_id,position,requirement,kind,answer,fact_hash,answered_at)
                VALUES(?,?,?,'required',?,?,?)""", [
                (key, 1, TITLE, "missing", None, "yesterday"),
                (key, 2, SKILL if key==2 else PAY, "supported", fact if key==2 else "stale", "yesterday"),
                (key, 3, PERKS, None if key==2 else "partial", None, None if key==2 else "yesterday")])
        db.execute("UPDATE jobs SET raw_text='Updated live copy with no qualifications.'")
        db.execute("INSERT INTO card_ratings VALUES(4,8,8,'now',9,8)")
        assert not list(checks.frozen(db, 1, MIXED, facts, title=TITLE))
    initialize_db(database)
    initialize_db(database)
    with connect_db(database) as db:
        assert db.execute("SELECT * FROM blind_reviews ORDER BY job_id").fetchall() == before
        assert db.execute("SELECT count(*) FROM retired_review_checks").fetchone()[0] == 11
        assert db.execute("SELECT count(*) FROM review_checks WHERE job_id IN (3,4)").fetchone() == (0,)
        assert db.execute("""SELECT requirement,answer,fact_hash FROM review_checks WHERE job_id=1
                           ORDER BY position""").fetchall() == [(line, None, None) for line in (TENURE, SKILL)]
        assert db.execute("""SELECT requirement,answer,fact_hash,answered_at FROM review_checks
            WHERE job_id=2 AND position=1""").fetchone() == (SKILL, "supported", fact, "yesterday")
    assert "11 lines set aside" in " ".join(reviews.summary(database))
    assert checks.panel(database, 1)["requirement"] == TENURE
    assert checks.panel(database, 2)["requirement"] == TENURE
    assert checks.panel(database, 3) is None and checks.panel(database, 4) is None
    folder = database.parent/"clean"
    pilot.prepare(database, config, profile, folder)
    questions = [q for split in experiment.SPLITS for q in experiment.load(folder, split+"-questions")]
    assert [r["quote"] for r in questions] == [SKILL]
    assert sum(experiment.manifest(folder)["counts"].values()) == 4


def test_bad_line_button_rotates_only_unused_quotes_and_rejects_stale_replies(database, add, config):
    preferred = "Experience with causal inference in Python."
    extra = "Familiarity with retail inventory management."
    add(1, title=TITLE, raw=MIXED + "\nNice to have\n" + preferred + "\n" + extra)
    reviews.batch(database, config, now=NOW)
    reviews.record(database, 1, 9, 5)
    checks.answer(database, checks.pending(database), "supported")
    checks.answer(database, checks.pending(database), "missing")
    original = checks.pending(database)
    assert original["requirement"] == preferred and original["kind"] == "preferred"

    async def run():
        view = RequirementPanel(database, replace(SETTINGS, review_channel_id=109), original)
        assert len(view.to_components()[0]["components"]) == 5
        owner, stale = CheckClick(), CheckClick()
        await _click(view, "Bad line", owner)
        assert owner.view.check["requirement"] == extra
        await _click(view, "Missing", stale)
        assert "Already updated" in stale.reply
    asyncio.run(run())
    assert checks.pending(database)["answer"] is None
    checks.answer(database, checks.pending(database), "irrelevant")
    assert checks.pending(database) is None
    with connect_db(database) as db:
        assert db.execute("SELECT work,fit FROM blind_reviews").fetchone() == (9,5)
        assert db.execute("SELECT count(*) FROM retired_review_checks WHERE reason='owner'").fetchone() == (2,)
        assert db.execute("SELECT answer FROM review_checks ORDER BY position").fetchall() == [
            ("supported",), ("missing",)]
    assert checks.panel(database, 1, manual=True)["total"] == 2
