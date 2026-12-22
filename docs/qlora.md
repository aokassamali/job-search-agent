# Fine-tuning and evaluating Qwen3.5-4B

See the [development research summary](scoring-research.md) for the recorded QLoRA results, frozen-model comparisons and advancement decisions.

## Collect independent ratings

Use the [local review desk](reviews.md#local-review-desk) or the [blind review channel](discord.md#requirement-checks). Rate interest in the actual duties and documented résumé fit independently. Read the complete posting. Leave salary, location and the application decision out of the scores. A fascinating job can be a poor fit.

The plan is 400 independent ratings. On about 120 jobs, mark two or three exact excerpts as Supported, Partial or Missing. Skip unclear lines. Use **Link a résumé bullet** in the local browser to associate a fact with a judgment. In Discord, **Show résumé excerpts** passes the excerpts through Discord. Without a link the support judgment still trains the model. Only explicitly linked examples can evaluate evidence choice. Open **Checks** in the browser or **Pending checks** in Discord to resume unfinished questions. Free-text notes, ordinary card ratings, exposed answers, applications and model rationales never become labels.

Use this local command to check inventory, independent ratings, linked facts and unanswered checks.

```sh
uv run --offline --no-sync jobagent reviews --inventory
```

Check the first 30 ratings for a sensible range and use **Bad line** for boilerplate. Archived lines stay out of new experiments. Existing snapshots are immutable, so use a new name after correcting labels. Use the same résumé version and rating rubric throughout. A changed linked fact blocks preparation until you supply the matching profile or revise the link. Never use a résumé tailored to a specific test job as an input.

## Freeze a private experiment in WSL

The nightly service never imports the ML stack, loads these adapters or changes decisions from an experiment. A development experiment needs independent employers in training and development plus at least one labeled training requirement. A small early run is for troubleshooting. Use a fresh name each time you add ratings. There is no 100-rating gate.

```sh
cd ~/job-search-agent
uv run --offline --no-sync jobagent qlora prepare week1
```

Under the ignored data/experiments/week1 directory, this freezes the profile, goals, track rubrics, score floors, descriptions, owner ratings and separate question and answer files. Employer hashes determine roughly 70% train, 10% development and 20% held out. Those are expected fractions of employers, so 400 jobs will not necessarily split into exactly 280/40/80. Identical normalized descriptions, overlapping employers and repeated job IDs are rejected. Inspect near-duplicate agency repostings separately if these affect your results.

**Only qlora-dev.json goes to the development worker.** It contains sensitive résumé facts, goals, posting text, training targets and unlabeled development prompts. It omits held-out prompts, all development and held-out answers, owner notes, source links as metadata, the database and environment file. Posting text and the profile itself may contain identifying information. Review the file before transferring it. Keep the local directory, requests, results and adapters private. Nothing uploads during preparation.

For the most complete comparison, run the optional [local pilot](experiments.md) on the same snapshot before importing predictions. This uses the WSL GPU and llama.cpp for a separate baseline. You can do this while the remote training is underway, or skip it to keep WSL idle.

```sh
uv run --offline --no-sync jobagent pilot run week1
```

## RunPod training

Wait to rent compute until you have the data ready. Use an existing, trusted single-GPU Linux Pod with full [SSH over exposed TCP](https://docs.runpod.io/pods/configuration/use-ssh), the matching WSL key and Python 3.12 with venv. A PyTorch 2.10 CUDA image will avoid unnecessary downloads. A 24 GB or larger NVIDIA GPU is a starting recommendation. Actual memory depends on the longest posting. Leave room in /workspace for the model cache, both adapters and the isolated environment. Check your Pod's quoted price, credit balance and storage settings.

The helper only connects to a Pod you specify. It cannot provision, stop or delete one. Use the public host and mapped TCP port in Connect. Keep the SSH private key on your own machine. No RunPod API key, GitHub credentials or Discord token are needed. Check the SSH host fingerprint before trusting the first connection.

```sh
cd ~/job-search-agent
read -rp 'Pod host or IP: ' POD_HOST
read -rp 'SSH TCP port: ' POD_PORT
# Optional if the key is outside the default SSH paths
# export POD_KEY="$HOME/.ssh/my_runpod_key"
bash training/runpod.sh upload-dev week1 "$POD_HOST" "$POD_PORT"
bash training/runpod.sh status week1 "$POD_HOST" "$POD_PORT"
```

Upload-dev transfers the private development request and three worker files via SCP. It creates a new restricted directory under /workspace, launches a detached process, installs training packages only into the Pod environment and prints progress to dev.log. The Pod needs access to the public Python and Hugging Face package and model downloads. It never runs job text as code. Check status for the longest input, adapter parameter counts, training steps, mean losses and **Worker exit code 0**. A successful SSH return alone only means the process launched. A nonzero worker exit requires checking the log. Use a fresh run directory for a retry. An epoch checkpoint is saved for each adapter, without optimizer state or mid-epoch resume.

After a successful development run, fetch predictions and back up both private adapters. The fetch command runs the local comparison. The backup command verifies each file against the saved hashes.

```sh
bash training/runpod.sh fetch-dev week1 "$POD_HOST" "$POD_PORT"
bash training/runpod.sh backup week1 "$POD_HOST" "$POD_PORT"
uv run --offline --no-sync jobagent qlora report week1
```

**Stop the Pod promptly when idle.** Detached training does not stop billing. Check the [RunPod storage rules](https://docs.runpod.io/pods/storage/types) for your Pod. A normal volume disk under /workspace survives a stop and is deleted on termination. Back up the adapters before terminating. For the final pass the helper expects the original workspace and training environment. A changed host or port after restart requires updating the shell variables.

## Final evaluation

Choose the procedure, scoring thresholds and versions on development results. Reserve a final pass for the selected full training run. If comparing to the local pilot, finish the optional local final replay on that same snapshot. Do not change the model or selection based on those results.

```sh
# Optional if the WSL pilot was run
uv run --offline --no-sync jobagent pilot evaluate week1 --final
```

The next command locks the development comparison and writes a separate request with unlabeled held-out prompts, hashes and configuration. It contains no training examples. This request also contains private résumé facts and job text. The worker verifies the exact environment and adapter hashes before inference. It cannot train in final mode.

```sh
uv run --offline --no-sync jobagent qlora prepare week1 --final
bash training/runpod.sh upload-final week1 "$POD_HOST" "$POD_PORT"
bash training/runpod.sh status week1 "$POD_HOST" "$POD_PORT"
# After the holdout log shows exit code 0
bash training/runpod.sh fetch-final week1 "$POD_HOST" "$POD_PORT"
uv run --offline --no-sync jobagent qlora report week1 --final
```

Stop the Pod after retrieving results. The final comparison refuses to overwrite an existing report. A new name does not produce fresh employers. Repeatedly choosing methods against the same holdout compromises its usefulness.

## What is being compared

| Method | Inputs and learning |
|---|---|
| bm25 | Mean ratings of up to five similar training postings retrieved by BM25, rounded to the nearest level. Falls back to the training mean when there are no shared terms. |
| hybrid | Optional existing local work, qualification and evidence pipeline, replayed on frozen postings. |
| direct | Optional installed GGUF using the same score prompts as the local output heads. |
| adapter | Optional local GGUF with two rank-four score corrections. |
| nf4 | Frozen four-bit Qwen control on the training GPU. |
| scores | QLoRA trained on work and fit ratings only. |
| joint | QLoRA trained on work, fit, requirement support and explicitly linked evidence. |

The worker loads the text backbone of [Qwen3.5-4B](https://huggingface.co/Qwen/Qwen3.5-4B) at a pinned revision. It trains rank-eight [PEFT LoRA adapters](https://huggingface.co/docs/peft/developer_guides/quantization) in internal linear layers with double-quantized NF4 weights frozen. Both variants use the same number of updates. The score-only variant repeats shuffled score examples to match the joint training budget. Both use seed 7, two epochs, batch size one, gradient accumulation up to eight, gradient checkpointing and AdamW at 0.0001. The loss is categorical cross-entropy over valid single-token choices at the final position. The worker rejects oversized inputs in advance. It never silently shortens a job or résumé.

Work sees the posting and goals. Fit sees the posting, résumé and professional years. Support sees a specific excerpt and résumé evidence. The evidence task asks for one fact from a deterministically shuffled list. Profiles above 62 distinct facts need a different choice encoding. No generated explanations are required. The NF4 control isolates the adapter effect from GGUF differences. Learned weights remain experimental and do not plug directly into the current llama.cpp bot.

## Measure the result

Before looking at final results, record the primary question. Does joint training reduce fit error against the NF4 control while recovering strong fits without an unacceptable rise in false positives? Compare joint against scores to isolate the contribution of requirement labels.

- The private report lists paired work and fit mean absolute error, signed bias, coverage, precision and recall at 7 and 8, both-cutoff confusion counts, and automatic potential gap flags. The paired averages only use rows scored by all included methods for that task. Missing scores count as failures to qualify. Model gap flags are diagnostic.
- The joint minus NF4 fit MAE uses every paired worker case. Negative favors joint. The 95% percentile interval uses 1,000 paired employer bootstrap draws. Few employers or positive examples imply substantial uncertainty. Report actual counts alongside percentages.
- Requirement macro-F1 is only reported when all three classes occur. Rows of the confusion matrix are owner labels and columns are predictions in Supported, Partial, Missing order. False support includes Partial or Missing called Supported. Evidence accuracy measures exact agreement with the one linked bullet. Other defensible bullets can count as misses.
- A sensitivity check removes the highest BM25 match and separately a low-overlap control. Counts include only Supported examples where the owner linked the highest match. A useful signal is support weakening more often after removal of that bullet. Redundant evidence can legitimately preserve a judgment.
- Binary nDCG@3 uses fully rated split-specific days with at least four jobs and a positive under both configured floors. It ranks by passing both floors, fit, work and a stable tie break. This is an offline comparison. The production queue scans for freshness and stops early. Practice oversamples borderline cases. These results cannot estimate daily yield, interviews or offers.

For optional learning curves, use the same frozen name with --train-jobs 50, 100 or 200 on qlora prepare and compare. Choose sizes no larger than the actual training partition. The nested subsets retain complete jobs and use the same development employers. Transfer each resulting qlora-dev-N.json to a separate worker output directory. The SSH helper handles only the full experiment. Run the worker directly for a subset, then return its dev-results.json.

```sh
# On the training machine with the isolated dependencies installed
python training/qwen.py qlora-dev-50.json --out curve50
# In WSL after copying the corresponding predictions back
uv run --offline --no-sync jobagent qlora compare week1 --train-jobs 50 --results data/curve50/dev-results.json
```

For a résumé, state that this is single-user matching, report the actual number of training and held-out jobs separately, name the control and give the measured difference with its uncertainty. Only claim an improvement after the held-out results support it.

## Software checks

The main offline suite needs no training packages. To exercise actual 4-bit updates in a separate environment, install training/requirements.txt with a compatible PyTorch build and run the following. It uses the public tokenizer and a temporary, randomly initialized two-layer Qwen3.5 fixture on CPU. Supply --tokenizer PATH for a completely local check. It verifies gradient flow, different saved weights, reload, frozen inference and rejection of oversized inputs. This checks software mechanics only.

```sh
python training/smoke.py
```
