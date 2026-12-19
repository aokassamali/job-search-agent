import asyncio
from dataclasses import replace
import json
from unittest.mock import AsyncMock

import pytest

from jobagent.db import connect_db, initialize_db, SCHEMA_VERSION
from jobagent.pipeline import annotations as checks, reviews
from jobagent.discord_bot import ReviewActions, RequirementPanel
from test_reviews import NOW, add, config
from test_discord_bot import FakeInteraction, FakeMessage, SETTINGS, _click


POST = """Responsibilities
Design product experiments to measure growth.
Analyze weekly trends for market {}.
Requirements
Three years of experience building demand forecasts.
Master's degree in operations research required.
Preferred qualifications
Strong leadership skills."""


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
                assert got == ["required", "required", "duty"]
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
        owner.edit_message = AsyncMock()
        await _click(panel, "Partial", owner)
        assert owner.edit_message.await_args.kwargs["view"].check["position"] == 2
        recovered = FakeInteraction(34, message, channel_id=109)
        await _click(ReviewActions(database, settings), "Pending checks", recovered)
        assert recovered.view.check["position"] == 2
        owner.send_message = AsyncMock()
        await _click(ReviewActions(database, settings), "Requirements", owner)
        payload = owner.send_message.await_args.kwargs
        assert payload["ephemeral"] and payload["allowed_mentions"].to_dict() == {"parse": []}
        assert payload["view"].check["position"] == 2
        await _click(payload["view"], "Missing", owner)
        panel = owner.edit_message.await_args.kwargs["view"]
        await _click(panel, "Show résumé excerpts", owner)
        chooser = owner.edit_message.await_args.kwargs["view"]
        assert len(chooser.picker.options) == 2 and chooser.to_components()
        chooser.picker._values = [chooser.picker.options[0].value]
        await chooser.picker.callback(owner)
        selection = owner.edit_message.await_args.kwargs["view"]
        await _click(selection, "Supported", owner)
        assert "Checks saved" in owner.edit_message.await_args.kwargs["content"]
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
