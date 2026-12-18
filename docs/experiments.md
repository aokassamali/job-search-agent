# Train and evaluate personalized Qwen scores

This is an offline experiment. The nightly service does not load the resulting weights. Run commands in the repository root in WSL. The service installer already records the model and server paths. You can also export `JOBAGENT_MODEL_PATH` and `JOBAGENT_LLAMA_SERVER` in your shell.

## Before collecting any labels

```sh
uv run --offline --no-sync jobagent pilot smoke
```

This trains on four fictional jobs and compares three methods on a fifth. It uses the sample résumé and temporary files. The scores are useful for checking the software only. The command requires the actual local model, an idle server port and sufficient memory. It leaves an existing listener alone.

## First personal experiment

Use **Rate** on blind practice cards. The following commands show progress and run the first experiment.

```sh
uv run --offline --no-sync jobagent reviews --inventory
uv run --offline --no-sync jobagent pilot run first
```

Choose a short name such as `first` or `week1`. A fresh name freezes a new copy of the independent ratings, original job descriptions, scoring profile, rubric text, track assignments and score thresholds. Repeating the same name reuses that snapshot and any completed adapter. Use a new name to include more ratings. Ratings arriving while the job runs stay in SQLite for the next snapshot.

The original blind review split keeps about one in five employers for the final test. Within the remaining employers a second stable hash reserves one in eight for development. The expected employer split is about 70% training, 10% development and 20% final holdout. Job counts vary. Repeated job IDs, repeated descriptions and employers spanning partitions cause an error. The trainer reads only training labels. Model scores, free-text notes, regular card ratings, applications, exposed answers and passes never become training targets.

A first comparison needs both training and development examples. Inspect the training score distributions and the number of paired evaluations. A handful of examples or a training set with no strong fits cannot establish whether this improves recommendations. Compare the same model on a wider sample as you collect more ratings. Keep the final examples out of model selection.

## What changes during training

There are two independent low-rank adapters. Work sees the full stored posting, career goals and relevant track rubrics. Fit sees the full posting, résumé facts with their origins and the professional experience field. Each prompt asks for one of ten single-token letters corresponding to scores 1 through 10. A score is the highest-probability choice. The direct control uses the exact same prompts, code mapping and GGUF as the adapted model. Older free-form direct Qwen runs used a different prompt and are not directly comparable.

The [llama.cpp server](https://github.com/ggml-org/llama.cpp/blob/b13132/tools/server/README.md) runs sequentially in generation and last-token embedding modes. The first pass requests probabilities over all ten choices with equal logit bias, temperature one and top-k ten. The second reuses the identical prompt token IDs to obtain the hidden vector. The pilot rejects incomplete probability distributions and oversized prompts. It never trims a long résumé or description to fit.

For each task the trainer adds a rank-four update to the score logits, using the last hidden vector centered and scaled from training data with a constant coordinate for bias. It optimizes cross-entropy for 24 deterministic full-batch AdamW steps in Python. The frozen base logits preserve the model's original preference between scores. The adapter can learn which patterns change the rating. It cannot teach the backbone to extract new evidence or generate explanations. This is an output-layer experiment, distinct from attention-layer QLoRA. The saved JSON weights are specific to this scorer and cannot be loaded with the llama.cpp LoRA flag.

## Reading the result

```sh
uv run --offline --no-sync jobagent pilot status first
uv run --offline --no-sync jobagent pilot report first
```

- **Hybrid** replays the current work, qualification and evidence pipeline on the frozen cases. It skips live links, source calls, production score writes and existing model traces.
- **Direct** scores the two tasks with the base Qwen model.
- **Adapter** uses the same base predictions with the two learned corrections.

Mean absolute error uses jobs with scores from all three methods for the relevant task. Check coverage alongside error. Threshold counts cover every example. A missing score cannot pass, so a missed strong fit counts against recall. Fit at 7 includes stretches and fit at 8 counts strong matches. The combined decision uses the configured fit minimum and the work minimum for each location. Work thresholds are reconstructed from the stored location and posting text. Blind snapshots omit separate source salary metadata, so a market-specific salary exception may differ from the live filter.

The report also flags high fit scores with potential credential, tenure or ownership gaps. Inspect those before trusting a model. Flags are diagnostics and can be wrong. The private report JSON includes precision, recall and signed bias. Blind practice deliberately oversamples difficult cases. These metrics cannot estimate the number of offers, interviews or daily picks.

## Final check

Once you have chosen the model and reviewed its development results, run the final check once on that frozen experiment.

```sh
uv run --offline --no-sync jobagent pilot evaluate first --final
uv run --offline --no-sync jobagent pilot report first --final
```

The final run checks the snapshot, adapter, base model, server and development report. It refuses to overwrite a completed final report. Employer partitions persist across snapshots. Continually trying new runs against the same holdout would compromise the comparison. Reserve new employers for a fresh test if the model changes after this step. A better score never activates an adapter automatically.

## Operational details

- Run away from nightly scoring. The pilot shares its lock, loads one model at a time and terminates only servers it starts. Long runs can delay triage. A change to model weights, server binary or context requires a new experiment.
- The default context is 8,192 tokens. If a prompt is too long and memory permits, use a fresh name with `--context 12288` and repeat that value for subsequent evaluation commands. Longer inputs require more memory during embedding extraction. GPU memory use depends on your local build and prompts.
- For individual stages use `pilot prepare NAME`, `pilot train NAME` and `pilot evaluate NAME`. The last command computes all three predictions and prints the development comparison. The standalone `pilot hybrid NAME` replays only the hybrid method.
- The default private folder is `data/experiments/NAME/` under the ignored data directory. It contains résumé facts, posting text, labels, local model fingerprints, predictions and adapter weights. Keep the folder private. The pilot makes loopback requests only. No cloud account, paid training run, API key or additional Python dependency is needed.
