# Frozen-model comparison on development data

This is the sanitized Stage A research harness. It compares external scoring heads on fixed model outputs. It does not fine-tune a language model or connect to application delivery. See the [research findings](../../docs/scoring-research.md) for the historical results and their limitations.

The work question here uses generic descriptions of alignment with supplied goals. The original rubric, snapshot identifier, inputs, scores and fitted parameters stay private. The worker checksum covers the changed prompt. A new run needs a fresh cache and cannot be treated as an exact reproduction of the archived results.

## Scope and prerequisites

Use an authorized, isolated RunPod environment for all computation, including preparation, evaluation and tests. These commands assume the repository root, Python 3.12 or later and the existing project environment for the evaluator. The inference worker also needs Linux, an NVIDIA driver, curl and flock. The launcher does not provision machines, enforce a spending limit or stop a Pod. Arrange and verify the provider cutoff separately before starting work.

Use private directories and `umask 077`. The ignored `.sweep/` directory contains sensitive intermediate files, including text, embeddings, token IDs, logs, labels derived from predictions and input fingerprints. Keep it out of Git and public storage. The only published asset information in [assets.json](assets.json) identifies upstream model and runtime downloads.

## Prepare inputs on the evaluator

- Set `JOBAGENT_SWEEP_DATA` explicitly to a frozen `jobagent-scores-v1` experiment directory. There is no default dataset.
- Set `JOBAGENT_SWEEP_SNAPSHOT` to the independently recorded manifest digest from the freeze. Use the project's `experiment.digest(experiment.manifest(folder))` convention. This hashes compact, sorted UTF-8 JSON using SHA-256. Whitespace in the stored file is immaterial.
- Run `python -m training.sweep.export` to verify the pin and create `.sweep/inputs.json`. Missing or mismatched pins stop the export. The exporter accepts only training and development inputs. It builds separate work and fit questions and additional development requirement questions. It does not include the ratings.

## Run isolated inference

Unlabeled prompts are still private. Any transfer requires authorization. Use verified SSH and check file digests at both ends. A separate inference worker needs only `.sweep/inputs.json` plus `__init__.py`, `assets.json`, `download.py`, `extract.py` and `launch.sh` under `training/sweep/`. Keep evaluator files and credentials off that worker.

Run `bash training/sweep/launch.sh` in the worker root. Optional positional arguments restrict the run to one or more of `nemotron`, `granite` and `gemma`. The launcher downloads the pinned public runtime and weights, verifies file sizes and hashes, and uses a loopback server. Matching completed rows can be resumed. Keep logs private.

Verify and copy each completed `.sweep/<model>/scores.json` into `.sweep/returns/<model>/` on the evaluator. Granite and Gemma also need `hidden.json`. Inspect truncation and missing rows before releasing temporary storage. Confirm termination separately.

## Verify and score on the evaluator

Keep the same pin, inputs and worker code for all steps.

```sh
python -m training.sweep.evaluate verify
python -m training.sweep.evaluate fit
python -m training.sweep.evaluate compare
python -m training.sweep.tables
```

Each `evaluate` command accepts optional model names. The fit step supports `--workers 1` for serial work. Five employer groups form the folds. Each task has a separate head. Selection uses pooled out-of-fold mean absolute error averaged across work and fit, then target Brier score and declaration order. The fit step locks development predictions before the comparison reads development ratings.

The comparison checks the frozen historical benchmark, including the direct, hybrid and external-head development files, the QLoRA prediction bundle and its development report. It also needs development requirement answers without linked evidence. It stops if historical results cannot be reconciled. The report and long-format table stay private under `.sweep/report.json` and `.sweep/metrics.csv`.

## Replay the earlier shortlist rules

The two scripts at the repository root take a frozen comparison directory as their only argument and print aggregate results. They validate saved predictions without model inference. They need `manifest.json`, `dev.json`, `dev-labels.json`, `dev-hybrid.json`, `dev-adapter.json`, `qlora-dev-predictions.json` and `qlora-dev-report.json`.

```sh
python gold_v1_replay.py "$JOBAGENT_SWEEP_DATA"
python shortlist_mix.py "$JOBAGENT_SWEEP_DATA"
```

The first script uses the original high-fit target. The second also compares revised target, stretch and backup tiers. Neither replays live eligibility or delivery. Neither reads the final split.
