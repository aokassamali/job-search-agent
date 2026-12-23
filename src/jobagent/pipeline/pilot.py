"""Private, explicitly invoked experiments. No production writes or external inference."""

from collections import Counter
from dataclasses import asdict, replace
from datetime import UTC, datetime
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

import httpx

from jobagent.db import StoredJob, connect_db, stage_lock
from jobagent.pipeline import annotations, experiment as xp, reviews, score_adapter
from jobagent.pipeline.filters import EligibilityDecision, evaluate_job, load_filter_policy
from jobagent.pipeline.normalize import Job
from jobagent.pipeline.qualifications import CRITERIA_VERSION
from jobagent.pipeline.selection import selection_rules
from jobagent.pipeline.matching import Requirements
from jobagent.pipeline.triage import CandidateProfile, _load_settings, _read_rubric, load_profile
from jobagent.pipeline.qwen_research import SCORE_REVISION, _constraints, _score_job
from jobagent.providers.local import LocalModel
from jobagent.providers import score_features
from jobagent.providers.server import model_server


def partition(company, stored):
    if stored != reviews._split(company):
        raise ValueError("Review partition differs from the frozen employer. Check the original labels.")
    if stored == "holdout":
        return stored
    # One eighth of non-holdout employers, independent of rating dates or values.
    key = xp.digest(["dev-v1", reviews._employer(company)])
    return "dev" if int(key[:16], 16) % 8 == 0 else "train"


def _posting(item):
    return Job(source="review", company="Employer", title=item["title"], location=item["location"],
               url="https://example.invalid/review", ats=None, posted_at=None, raw_text=item["text"],
               dedupe_key=str(item["job_id"]))


def _flags(post, profile):
    """Diagnostic flags only. They are never used as training inputs or owner labels."""
    credential, specialist, requirement, years, ownership = _constraints(post, Requirements.extract(post.raw_text), profile)
    return [key for key, flagged in (
        ("credential", credential), ("specialized_tenure", specialist),
        ("total_tenure", requirement and requirement[0] > years), ("ownership", ownership)
    ) if flagged]


def prepare(db_path, config, profile_path, directory):
    policy = load_filter_policy(config)
    rules = selection_rules(config)
    profile = load_profile(profile_path)
    context = {"profile": asdict(profile), "rubrics": {t.name: _read_rubric(t, db_path.parent) for t in policy.tracks},
               "fit_floor": rules.fit, "score_version": [SCORE_REVISION, CRITERIA_VERSION]}
    groups = {s: [] for s in xp.SPLITS}
    checks = {s: [] for s in xp.SPLITS}
    with connect_db(db_path, read_only=True) as db:
        db.execute("BEGIN")
        have_checks = db.execute("SELECT 1 FROM sqlite_schema WHERE name='review_checks'").fetchone()
        for key, raw, old_split, work, fit, day in db.execute("""
                SELECT job_id,snapshot,split,work,fit,day FROM blind_reviews
                WHERE independent=1 AND passed=0 AND rated_at IS NOT NULL ORDER BY job_id"""):
            post = json.loads(raw)
            split = partition(post["company"], old_split)
            item = {"job_id": key, "employer": xp.digest(reviews._employer(post["company"])),
                    "text": post["raw_text"], "title": post["title"], "location": post.get("location") or ""}
            # Reconstruct the current track choices without disqualifying historical reviews by age.
            decision = evaluate_job(StoredJob(key, _posting(item), "", False), policy,
                                    cutoff=datetime(2000, 1, 1, tzinfo=UTC))
            item["tracks"] = list(decision.tracks)
            item["review_day"] = day
            if have_checks:
                checks[split].extend(annotations.frozen(db, key, item["text"], profile.facts, title=item["title"]))
            item["work_floor"] = policy.alignment_floor(item["location"], item["text"], None, rules.alignment)
            item["flags"] = _flags(decision.job.posting, profile)
            groups[split].append((item, {"job_id": key, "work": work, "fit": fit}))
    return xp.snapshot(directory, context, groups, checks=checks)


def summary(directory):
    meta = xp.manifest(directory)
    yield "Snapshot " + xp.digest(meta)[:12] + " · " + " · ".join(f"{s} {meta['counts'][s]}" for s in xp.SPLITS)
    train = xp.load(directory, "train-labels")
    for task in xp.TASKS:
        counts = Counter(r[task] for r in train)
        yield f"Training {task} · " + (" · ".join(f"{n}/10 × {counts[n]}" for n in sorted(counts)) or "empty")
    if not train or not meta["counts"]["dev"]:
        yield "More independently rated employers needed for a train vs. development comparison."
    if train and len({r["fit"] >= 7 for r in train}) < 2:
        yield "Warning · training covers only one side of the 7/10 fit threshold."


def replay(directory, split, config, context_size=8192):
    """Replay historical Qwen scoring on frozen postings with no triage cache or trace writes."""
    context = xp.load(directory, "context")
    cases = xp.load(directory, split)
    if not cases:
        raise ValueError(f"No {split} jobs in the snapshot.")
    if context["score_version"] != [SCORE_REVISION, CRITERIA_VERSION]:
        raise ValueError("Hybrid scoring changed. Prepare a new snapshot.")
    settings = replace(_load_settings(config, load_filter_policy(config).maximum_required_years), parallel_slots=1)
    profile = CandidateProfile(**context["profile"])
    rows = []
    with (model_server(settings, project_dir=config.parent, benchmark=False, context=context_size),
          httpx.Client(timeout=120, trust_env=False, follow_redirects=False) as client):
        model = LocalModel.connect(client, settings.base_url, settings.model)
        for index, item in enumerate(cases, 1):
            row = {"job_id": item["job_id"], "work": None, "fit": None}
            if not item["tracks"]:
                row["error"] = "no_track"
            else:
                decision = EligibilityDecision(StoredJob(item["job_id"], _posting(item), "", False),
                                               "unknown", "unknown", "eligible", tuple(item["tracks"]))
                score, attempts = _score_job(model, decision, profile, context["rubrics"])
                if score is None:
                    failure = next(a for a in reversed(attempts) if a.get("error"))
                    row["error"] = failure.get("failure_kind") or "invalid"
                    partial = failure.get("partial", {})
                    row.update(work=partial.get("work_alignment"), fit=partial.get("fit"))
                else:
                    row["work"] = score["work_alignment"]
                    if score["track"] == "other":
                        row["error"] = "other_track"
                    else:
                        row["fit"] = score["fit"]
            rows.append(row)
            print(f"Historical Qwen replay {index}/{len(cases)}", flush=True)
    xp.save_predictions(directory, split, "hybrid", rows,
                        {"model_id_hash": xp.digest(model.model), "versions": context["score_version"]})


def report(directory, split):
    result = xp.compare(directory, split)
    xp.save(directory / f"{split}-report.json", result)
    for line in xp.describe(result):
        print(line)


def experiment_dir(db_path, name):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", name):
        raise ValueError("Use a short run name with letters, digits, underscores or hyphens.")
    folder = db_path.parent / "experiments" / name
    if folder.is_symlink() or folder.parent.is_symlink():
        raise ValueError("Keep experiments inside the private data directory.")
    return folder


def _settings(config):
    return replace(_load_settings(config, load_filter_policy(config).maximum_required_years), parallel_slots=1)


def train(folder, config, size):
    if (folder / "adapter.json").exists():
        raise ValueError("An adapter already exists. Use evaluate or choose a new run name.")
    examples = xp.load(folder, "train")
    if not examples:
        raise ValueError("No independent training examples in this snapshot.")
    context = xp.load(folder, "context")
    labels = {r["job_id"]: r for r in xp.load(folder, "train-labels")}
    runtime = score_features.identity(config.parent, size)
    features = score_features.extract(_settings(config), config.parent, size, context, examples)
    heads = {}
    for task in xp.TASKS:
        heads[task] = score_adapter.fit([(*features[key, task], label[task]) for key, label in labels.items()])
        print(f"{task} · training loss {heads[task]['initial_loss']:.3f} → {heads[task]['final_loss']:.3f}")
    artifact = {"snapshot": xp.digest(xp.manifest(folder)), "runtime": runtime, "heads": heads,
                "steps": score_adapter.STEPS, "rank": score_adapter.RANK, "seed": score_adapter.SEED}
    xp.save(folder / "adapter.json", artifact)


def evaluate(folder, split, config, size):
    if not (folder / "adapter.json").is_file():
        raise ValueError("No trained adapter. Run the training step for this experiment first.")
    if split == "holdout":
        if (folder / "holdout-report.json").exists():
            raise ValueError("Final report already exists. Read it with report --final.")
        if not (folder / "dev-report.json").is_file():
            raise ValueError("Finish the development comparison before using --final.")
    adapter = xp.read(folder / "adapter.json")
    if adapter["snapshot"] != xp.digest(xp.manifest(folder)):
        raise ValueError("The adapter belongs to another snapshot.")
    runtime = score_features.identity(config.parent, size)
    if adapter["runtime"] != runtime:
        raise ValueError("Model, server or context differs from the training run.")
    runtime["adapter"] = xp.digest(adapter)
    if split == "holdout":
        dev = xp.read(folder / "dev-adapter.json")
        if dev["runtime"] != runtime or xp.read(folder / "dev-report.json") != xp.compare(folder, "dev"):
            raise ValueError("Finish development evaluation with this adapter before final evaluation.")
    cases = xp.load(folder, split)
    if not cases:
        raise ValueError(f"No {split} examples. Prepare a new run after more employers have been rated.")
    features = score_features.extract(_settings(config), config.parent, size, xp.load(folder, "context"), cases)
    direct, tuned = [], []
    for case in cases:
        key = case["job_id"]
        before, after = {"job_id": key}, {"job_id": key}
        for task in xp.TASKS:
            before[task], after[task] = score_adapter.predict(adapter["heads"][task], *features[key, task])
        direct.append(before)
        tuned.append(after)
    xp.save_predictions(folder, split, "direct", direct, runtime)
    xp.save_predictions(folder, split, "adapter", tuned, runtime)
    del features
    replay(folder, split, config, size)
    report(folder, split)


def smoke(config, size):
    """Use only fictional postings, the public sample profile and a disposable directory."""
    print("Synthetic pipeline check only. Scores here say nothing about personal accuracy.", flush=True)
    groups = {s: [] for s in xp.SPLITS}
    fixtures = [
        ("train", 9, 8, "Design product experiments. Experience testing conversion changes required."),
        ("train", 5, 5, "Reconcile monthly sales totals and maintain dashboards in Excel."),
        ("train", 9, 3, "Develop causal models. A PhD in mathematics is required."),
        ("train", 8, 9, "Evaluate retrieval models in Python against human labels."),
        ("dev", 8, 8, "Measure product changes by designing experiments and analyzing activation funnels."),
    ]
    for i, (split, work, fit, text) in enumerate(fixtures, 1):
        groups[split].append(({"job_id": i, "title": "Data Analyst", "location": "Seattle, WA", "text": text,
                               "tracks": ["da"], "employer": f"fixture-{i}", "work_floor": 7},
                              {"job_id": i, "work": work, "fit": fit}))
    with TemporaryDirectory() as temp:
        folder = Path(temp) / "smoke"
        xp.snapshot(folder, {"profile": asdict(load_profile(Path("sample_data/master_resume.yaml"))),
                             "fit_floor": 7, "rubrics": {"da": "Prefer product experiments over routine reporting."},
                             "score_version": [SCORE_REVISION, CRITERIA_VERSION]}, groups)
        train(folder, config, size)
        evaluate(folder, "dev", config, size)
        print("Synthetic check completed. Temporary model files will be discarded.")


def run(args, db_path):
    if args.action == "smoke":
        db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with stage_lock(db_path, "triage_database"), stage_lock(db_path, "models"):
            return smoke(args.config, args.context)
    folder = experiment_dir(db_path, args.name)
    if args.action == "prepare" or (args.action == "run" and not folder.exists()):
        prepare(db_path, args.config, args.profile or db_path.parent / "master_resume.yaml", folder)
    elif args.action == "run":
        print("Reusing frozen ratings and profile. Use a fresh name to include later ratings.")
    if args.action in ("prepare", "status", "run"):
        for line in summary(folder):
            print(line)
    if args.action in ("prepare", "status"):
        return
    split = "holdout" if args.final else "dev"
    if args.action == "report":
        return report(folder, split)
    with stage_lock(db_path, "triage_database"), stage_lock(db_path, "models"):
        if args.action == "hybrid":
            return replay(folder, split, args.config, args.context)
        if args.action == "train":
            return train(folder, args.config, args.context)
        if args.action == "run" and not (folder / "adapter.json").exists():
            if not xp.manifest(folder)["counts"]["dev"]:
                raise ValueError("No development employers yet. Prepare a new run with more independent reviews.")
            train(folder, args.config, args.context)
        evaluate(folder, split, args.config, args.context)
