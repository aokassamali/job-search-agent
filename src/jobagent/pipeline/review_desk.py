"""Owner-only review actions. Keep scores, sampling groups and split assignments off the wire."""

from dataclasses import asdict
import sqlite3

from jobagent.applications import public_link
from jobagent.db import connect_db
from jobagent.pipeline import annotations, reviews
from jobagent.pipeline.review_sections import sections


def _stats(path):
    with connect_db(path, read_only=True) as db:
        rated, passed = db.execute("""SELECT count(*) FILTER (WHERE independent=1),
            count(*) FILTER (WHERE passed=1) FROM blind_reviews""").fetchone()
        pending, completed = db.execute("""SELECT coalesce(sum(pending),0), count(*) FILTER (WHERE labels>=2)
            FROM (SELECT job_id, sum(answer IS NULL) pending, count(nullif(answer,'skip')) labels
                  FROM review_checks JOIN blind_reviews USING(job_id) WHERE independent=1
                  AND job_id NOT IN (SELECT job_id FROM picks UNION SELECT job_id FROM stretch_picks
                                     UNION SELECT job_id FROM card_ratings) GROUP BY job_id)""").fetchone()
    return dict(rated=rated, goal=reviews.GOAL, passed=passed, pending=pending,
                checked=completed, target=annotations.TARGET)


def _posting(item):
    if not item:
        return None
    return dict(id=item.job_id, company=item.company, title=item.title, location=item.location,
                url=public_link(item.url), sections=[asdict(s) for s in sections(item.raw_text)])


def _history(path):
    with connect_db(path, read_only=True) as db:
        db.row_factory = sqlite3.Row
        return [dict(r) for r in db.execute("""SELECT job_id AS id, json_extract(snapshot,'$.company') company,
            json_extract(snapshot,'$.title') title, work, fit, day FROM blind_reviews
            WHERE independent=1 AND passed=0 ORDER BY rated_at DESC,job_id DESC""")]


def _check(row):
    if row:
        fields = ("position", "revision", "requirement", "kind", "total", "answer")
        return {k: row[k] for k in fields} | {"linked": bool(row["fact_hash"])}


def _current(path, key, request):
    pos = request.get("position")
    if type(pos) is not int or pos < 1 or type(request.get("revision")) is not int:
        raise ValueError("Select a valid question.")
    check = annotations.panel(path, key, position=pos)
    if not check or any(check[k] != request.get(k) for k in ("revision", "requirement")):
        raise ValueError("This question changed. Open Checks to resume.")
    return check


def _save(path, item, request):
    key = item.job_id
    action = request["action"]
    if action == "pass":
        if item.done:
            raise ValueError("Already reviewed. Refresh for your next job.")
        reviews.record(path, key)
        if reviews.answer(path, key) != (None, None, ""):
            raise ValueError("This job was rated elsewhere. Refresh to continue.")
        return {"saved": "Passed"}
    previous = None
    if action == "edit":
        old = request.get("original")
        if not item.done or item.passed or not isinstance(old, list) or len(old) != 3:
            raise ValueError("Reopen this rating from History.")
        previous = tuple(old)
    elif item.done:
        raise ValueError("Already reviewed. Refresh for the next job or edit it in History.")
    work, fit, note = request.get("work"), request.get("fit"), request.get("note", "")
    if type(work) is not int or type(fit) is not int:
        raise ValueError("Choose both ratings first.")
    result = reviews.record(path, key, work, fit, note, editing=previous)
    if reviews.answer(path, key) != (work, fit, note.strip()):
        raise ValueError("The saved rating changed. Check History before editing.")
    if result.startswith("Saved separately"):
        return {"saved": "Already shown on the shortlist. Saved outside the blind set."}
    return {"saved": "Rating updated" if previous else "Rating saved",
            "check": _check(annotations.panel(path, key)) if not previous else None}


def _action(path, config, request):
    action = request.get("action")
    if action == "next":
        return {"item": _posting(reviews.next_example(path, config))}
    if action == "history":
        return {"history": _history(path)}
    if action == "pending":
        check = annotations.pending(path)
        return {"item": _posting(reviews.by_id(path, check["job_id"])) if check else None,
                "check": _check(check)}

    key = request.get("id")
    if type(key) is not int or not 0 < key < 2**63 or not (item := reviews.by_id(path, key)):
        raise ValueError("Open a job from the review queue.")
    if action in ("rate", "pass", "edit"):
        return _save(path, item, request)
    if action == "open":
        if not item.done or item.passed:
            raise ValueError("Choose a saved rating to edit.")
        return {"item": _posting(item), "original": reviews.answer(path, key)}
    if action == "manual":
        return {"item": _posting(item), "check": _check(annotations.panel(path, key, manual=True))}
    if action in ("evidence", "answer"):
        check = _current(path, key, request)
        if action == "evidence":
            try:
                return {"options": annotations.options(path, check["requirement"])}
            except (ValueError, OSError):
                raise ValueError("Résumé excerpts are unavailable. You can still answer without a link.") from None
        evidence = request.get("evidence")
        if evidence is not None and not isinstance(evidence, str):
            raise ValueError("Choose one résumé excerpt.")
        if evidence == "keep":
            evidence = check["fact_hash"]
        try:
            annotations.answer(path, check, request.get("verdict"), evidence)
        except (ValueError, OSError):
            if evidence:
                raise ValueError("Couldn’t save this link. Reopen Checks or choose a current résumé excerpt.") from None
            raise
        following = annotations.panel(path, key)
        if not following and check["answer"] and request["verdict"] != "irrelevant":
            following = annotations.panel(path, key, position=check["position"] + 1)
        return {"check": _check(following)}
    if action == "employer":
        result = reviews.employer_page(path, item)
        return {"status": result.status if result else "unverified",
                "url": result.destination if result and result.status == "active" else None}
    raise ValueError("Unknown review action.")


def respond(path, config, request):
    if not isinstance(request, dict) or not isinstance(request.get("action"), str):
        raise ValueError("Choose a review action.")
    return _action(path, config, request) | {"stats": _stats(path)}
