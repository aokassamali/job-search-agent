"""Standalone, single-GPU QLoRA worker. Only consumes explicitly exported, private JSON."""
import argparse
from hashlib import sha256
import importlib.metadata
import json
import os
from pathlib import Path
import random
import time

os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
os.environ["HF_HUB_DISABLE_IMPLICIT_TOKEN"] = "1"

import torch
from peft import LoraConfig, PeftModel, get_peft_model, prepare_model_for_kbit_training
from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig

BASE = "Qwen/Qwen3.5-4B"
REVISION = "851bf6e806efd8d0a36b00ddf55e13ccb7b8cd0a"
SEED = 7
RANK = 8
ACCUMULATION = 8
LR = 1e-4
TASKS = ("work", "fit", "support", "evidence", "remove", "control")


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                             allow_nan=False).encode()).hexdigest()


def save(path, obj):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(obj, indent=2, allow_nan=False) + "\n", encoding="utf8")
    temp.replace(path)


def tokenize(tokenizer, rows, training, context):
    encoded = []
    for row in rows:
        if set(row) != ({"key", "task", "messages", "codes"} | ({"label"} if training else set())):
            raise ValueError("Incorrect fields or unexpected evaluation label.")
        codes = row["codes"]
        if row["task"] not in TASKS or not codes or len(set(codes)) != len(codes):
            raise ValueError("Unknown task or duplicate choices.")
        if training and (row["task"] in ("remove", "control") or type(row["label"]) is not int
                         or not 0 <= row["label"] < len(codes)):
            raise ValueError("Invalid training target.")
        ids = tokenizer.apply_chat_template(row["messages"], tokenize=True, return_dict=False,
                                            enable_thinking=False, add_generation_prompt=True)
        if not ids or len(ids) > context:
            raise ValueError(f"{row['key']} needs {len(ids)} tokens. Raise --context. No text was truncated.")
        tokens = [tokenizer.encode(code, add_special_tokens=False) for code in codes]
        if any(len(t) != 1 for t in tokens) or len(set(t[0] for t in tokens)) != len(tokens):
            raise ValueError("Every answer must have a distinct, single-token encoding.")
        encoded.append((ids, [t[0] for t in tokens], row.get("label"), row["task"]))
    return encoded


def logits(model, example, device):
    ids, tokens, *_ = example
    inputs = torch.tensor([ids], device=device)
    # Compute only the last position. Backpropagate through the entire text backbone.
    return model(input_ids=inputs, use_cache=False, logits_to_keep=1).logits[0, -1, tokens].float()


@torch.inference_mode()
def predict(model, rows, device):
    model.eval()
    result = []
    for row in rows:
        values = logits(model, row, device)
        if not torch.isfinite(values).all():
            raise ValueError("Nonfinite predictions.")
        result.append(values.argmax().item())
    return result


def tune(base, rows, variant, device, epochs, out):
    torch.manual_seed(SEED)
    rng = random.Random(SEED)
    model = get_peft_model(base, LoraConfig(task_type="CAUSAL_LM", r=RANK, lora_alpha=2*RANK,
                                           target_modules="all-linear", lora_dropout=0.0, bias="none"))
    trainable = {n: p for n, p in model.named_parameters() if p.requires_grad}
    if not trainable or any("lora_" not in n or ".layers." not in n for n in trainable):
        raise ValueError("Expected only internal LoRA matrices to be trainable.")
    print(f"{variant} · {sum(p.numel() for p in trainable.values()):,} trainable parameters", flush=True)
    optimizer = torch.optim.AdamW(trainable.values(), lr=LR, weight_decay=0.01)
    subset = [r for r in rows if variant == "joint" or r[3] in ("work", "fit")]
    if not subset:
        raise ValueError("No jobs for training.")
    model.train()
    steps, losses = 0, []
    for epoch in range(epochs):
        # Match the number of updates. The score-only ablation repeats shuffled ratings.
        order = []
        while len(order) < len(rows):
            rng.shuffle(subset)
            order.extend(subset)
        order = order[:len(rows)]
        total = 0.
        for start in range(0, len(order), ACCUMULATION):
            batch = order[start:start+ACCUMULATION]
            optimizer.zero_grad(set_to_none=True)
            for ex in batch:
                loss = -logits(model, ex, device).log_softmax(-1)[ex[2]]
                if not torch.isfinite(loss):
                    raise ValueError("Nonfinite training loss.")
                total += loss.item()
                (loss / len(batch)).backward()
            norm = torch.nn.utils.clip_grad_norm_(trainable.values(), 1., error_if_nonfinite=True)
            if steps == 0 and not norm.item():
                raise ValueError("No adapter gradients.")
            optimizer.step()
            steps += 1
            if steps % 10 == 0:
                print(f"{variant} · epoch {epoch+1}/{epochs} · step {steps} · examples {start+len(batch)}/{len(order)}",
                      flush=True)
        losses.append(round(total/len(order), 6))
        print(f"{variant} · epoch {epoch+1} · mean loss {losses[-1]}", flush=True)
        model.save_pretrained(out, safe_serialization=True, save_embedding_layers=False)
    return model, {"steps": steps, "loss": losses, "parameters": sum(p.numel() for p in trainable.values())}


def fingerprint(folder):
    return {name: sha256((folder/name).read_bytes()).hexdigest()
            for name in ("adapter_config.json", "adapter_model.safetensors")}


def run(bundle, out, *, final, context=8192, epochs=2, fixture=None):
    """The fixture path is only used in a disposable synthetic test, never the CLI."""
    os.umask(0o077)
    if context <= 0 or epochs <= 0:
        raise ValueError("Use positive epochs and context.")
    if bundle.get("format") != "jobagent-qlora-v1" or bundle.get("split") != ("holdout" if final else "dev"):
        raise ValueError("Mismatched experiment or --final flag.")
    if (final and bundle["train"]) or not bundle["eval"]:
        raise ValueError("Final inference forbids training rows. Evaluation examples are required.")
    if not final and not any(row["task"] == "support" for row in bundle["train"]):
        raise ValueError("Collect training requirement judgments before comparing the two adapters.")
    destination = out / ("holdout-results.json" if final else "dev-results.json")
    if destination.exists():
        raise ValueError("Results already exist. Use a fresh directory for a new experiment.")
    if not fixture and not torch.cuda.is_available():
        raise ValueError("CUDA is required for the 4B run. No CPU fallback.")
    device = "cpu" if fixture else "cuda:0"
    dtype = torch.float32 if fixture else (torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16)
    base_id, revision = (str(fixture), None) if fixture else (BASE, REVISION)
    settings = {"base": base_id, "revision": revision, "seed": SEED, "rank": RANK,
                "batch": ACCUMULATION, "lr": LR, "epochs": epochs, "context": context,
                "quantization": "nf4-double", "dtype": str(dtype),
                "worker": sha256(Path(__file__).read_bytes()).hexdigest(),
                "packages": {p: importlib.metadata.version(p)
                             for p in ("torch", "peft", "transformers", "bitsandbytes", "accelerate")}}
    if final:
        lock = bundle["lock"]
        if settings != lock["settings"] or any(fingerprint(out/v) != lock["weights"][v] for v in ("scores","joint")):
            raise ValueError("Environment or adapter differs from the selected development run.")
    else:
        out.mkdir(mode=0o700, parents=True, exist_ok=False)
        lock = {"settings": settings, "request": digest(bundle), "weights": {}}
    tokenizer = AutoTokenizer.from_pretrained(base_id, revision=revision, trust_remote_code=False)
    train = tokenize(tokenizer, bundle["train"], True, context)
    evaluation = tokenize(tokenizer, bundle["eval"], False, context)
    print(f"Train {len(train)} · predict {len(evaluation)} · longest {max(len(r[0]) for r in train+evaluation)} tokens",
          flush=True)
    quant = BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_quant_type="nf4", bnb_4bit_use_double_quant=True,
                               bnb_4bit_compute_dtype=dtype)
    base, info = AutoModelForCausalLM.from_pretrained(
        base_id, revision=revision, quantization_config=quant, dtype=dtype, device_map={"": device},
        trust_remote_code=False, use_safetensors=True, output_loading_info=True)
    if info.get("missing_keys") or info.get("mismatched_keys") or not getattr(base, "is_loaded_in_4bit", False):
        raise ValueError("The base did not load completely in 4-bit mode.")
    if fixture:
        # Tiny linear-attention projections do not meet bitsandbytes' CPU packing block size.
        for module in base.modules():
            if hasattr(module, "support_avx512bf16_for_cpu"):
                module.support_avx512bf16_for_cpu = False
    base = prepare_model_for_kbit_training(base, use_gradient_checkpointing=True,
                                           gradient_checkpointing_kwargs={"use_reentrant": False})
    results = {"request": digest(bundle), "lock": lock, "methods": {}, "training": {}, "seconds": {},
               "device": "synthetic CPU" if fixture else torch.cuda.get_device_name()}
    for name in ("nf4", "scores", "joint"):
        if name == "nf4":
            model = base
        elif final:
            model = PeftModel.from_pretrained(base, str(out/name), is_trainable=False, local_files_only=True)
        else:
            model, results["training"][name] = tune(base, train, name, device, epochs, out/name)
            lock["weights"][name] = fingerprint(out/name)
        start = time.monotonic()
        results["methods"][name] = predict(model, evaluation, device)
        results["seconds"][name] = round(time.monotonic()-start, 3)
        print(f"{name} · predictions saved in memory · {results['seconds'][name]}s", flush=True)
        if name != "nf4":
            base = model.unload()
            del model
    save(destination, results)
    print(f"Finished · {destination}", flush=True)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("bundle", type=Path)
    cli.add_argument("--out", type=Path, required=True)
    cli.add_argument("--epochs", type=int, default=2)
    cli.add_argument("--context", type=int, default=8192)
    cli.add_argument("--final", action="store_true", help="Only load the two locked adapters for held-out inference")
    args = cli.parse_args()
    run(json.loads(args.bundle.read_bytes()), args.out, final=args.final, context=args.context, epochs=args.epochs)
