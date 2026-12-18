"""Extract the same input's score-token logits and last hidden state from a private llama.cpp process."""

from contextlib import contextmanager
from hashlib import file_digest
import math
from pathlib import Path
import shutil

import httpx

from jobagent.pipeline import experiment as xp
from jobagent.providers.local import LocalModelError, local_base_url
from jobagent.providers.server import _model_paths, model_server


def identity(project, context):
    model, exe = _model_paths(project)
    binary = shutil.which(exe)
    if not model or not Path(model).expanduser().is_file() or not binary:
        raise ValueError("Set up the WSL service or specify JOBAGENT_MODEL_PATH and JOBAGENT_LLAMA_SERVER.")
    def checksum(path):
        with Path(path).expanduser().open("rb") as f:
            return file_digest(f, "sha256").hexdigest()
    return {"gguf": checksum(model), "server": checksum(binary), "codes": xp.CODES, "context": context}


@contextmanager
def _worker(settings, project, context, batch=None):
    base = local_base_url(settings.base_url)
    if not base.endswith("/v1"):
        raise ValueError("Use the local llama-server /v1 endpoint.")
    with (model_server(settings, project_dir=project, benchmark=False, embedding_batch=batch, context=context),
          httpx.Client(base_url=base[:-3], timeout=300, trust_env=False, follow_redirects=False) as client):
        def post(path, **kwargs):
            try:
                response = client.post(path, json=kwargs)
                response.raise_for_status()
                return response.json()
            except (httpx.HTTPError, ValueError) as e:
                raise LocalModelError(f"Local {path} failed. Check the llama.cpp version, context and memory.") from e
        yield post


def _code_ids(post):
    codes = [post("/tokenize", content=c, add_special=False)["tokens"] for c in xp.CODES]
    if any(len(ids) != 1 for ids in codes) or len({ids[0] for ids in codes}) != len(codes):
        raise ValueError("This tokenizer needs a different set of single-token score codes.")
    return [ids[0] for ids in codes]


def _logits(post, tokens, codes):
    # Boost all ten codes equally so top-k returns the entire class distribution.
    # The sampled token is ignored. Temperature 1 preserves relative log probabilities.
    result = post("/completion", prompt=tokens, n_predict=1, n_probs=len(codes), seed=7,
                  logit_bias=[[i, 60.] for i in codes], post_sampling_probs=True,
                  top_k=len(codes), temperature=1., samplers=["top_k", "temperature"])
    if result.get("truncated"):
        raise ValueError("The local model truncated a prompt. Increase --context.")
    try:
        probs = {p["id"]: p["prob"] for p in result["completion_probabilities"][0]["top_probs"]}
        if set(probs) != set(codes) or not math.isclose(sum(probs.values()), 1., abs_tol=1e-4):
            raise ValueError
        return [math.log(probs[i]) for i in codes]
    except (ValueError, TypeError, KeyError, IndexError) as exc:
        raise ValueError("Expected ten nonzero score probabilities from llama.cpp. Check post_sampling_probs support.") from exc


def _vector(post, tokens):
    result = post("/embedding", content=tokens, embd_normalize=-1)
    try:
        vector, = result[0]["embedding"]
        if not isinstance(vector, list) or not vector or not all(map(math.isfinite, vector)):
            raise ValueError
        return vector
    except (TypeError, KeyError, ValueError, IndexError) as exc:
        raise ValueError("Expected a single last-token embedding from llama.cpp.") from exc


def extract(settings, project, context, profile, items):
    """Never send labels to a model. Reuse exact token IDs across sequential server modes."""
    if not items:
        raise ValueError("No examples in this partition. Collect more independent reviews.")
    inputs = {}
    with _worker(settings, project, context) as post:
        codes = _code_ids(post)
        for i, item in enumerate(items, 1):
            for task in xp.TASKS:
                messages = xp.prompts(profile, item, task)
                text = post("/apply-template", messages=messages, chat_template_kwargs={"enable_thinking": False})["prompt"]
                tokens = post("/tokenize", content=text, parse_special=True, add_special=True)["tokens"]
                if len(tokens) + 1 > context:
                    raise ValueError(f"Job {item['job_id']} {task} needs {len(tokens)+1} tokens. "
                                     "Increase --context. No text was truncated.")
                inputs[item["job_id"], task] = tokens, _logits(post, tokens, codes)
            print(f"Qwen scores {i}/{len(items)}", flush=True)
    # Pooled embeddings must fit a single microbatch. Do not allocate the full
    # configured context when the longest actual example is substantially shorter.
    longest = max(len(t) for t, _ in inputs.values())
    batch = min(context, max(512, math.ceil(longest/256) * 256))
    features = {}
    with _worker(settings, project, context, batch) as post:
        for i, item in enumerate(items, 1):
            for task in xp.TASKS:
                key = item["job_id"], task
                tokens, base = inputs[key]
                features[key] = _vector(post, tokens), base
            print(f"Qwen representations {i}/{len(items)}", flush=True)
    return features
