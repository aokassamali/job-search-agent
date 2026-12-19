"""Offline math check with synthetic data and random tiny Qwen3.5 weights. No 4B checkpoint."""
import argparse
import json
from pathlib import Path
import tempfile

import torch
from transformers import AutoTokenizer, Qwen3_5Config, Qwen3_5ForConditionalGeneration

import qwen


def tiny(directory, tokenizer):
    torch.manual_seed(7)
    config = Qwen3_5Config(
        text_config=dict(hidden_size=64, intermediate_size=128, num_hidden_layers=2,
                         num_attention_heads=4, num_key_value_heads=2, head_dim=16,
                         linear_num_key_heads=2, linear_num_value_heads=2,
                         linear_key_head_dim=16, linear_value_head_dim=16, vocab_size=248320,
                         layer_types=["linear_attention", "full_attention"], tie_word_embeddings=True,
                         rope_parameters={"rope_type": "default", "rope_theta": 10000.,
                                          "partial_rotary_factor": 0.5, "mrope_section": [1, 1, 2]}),
        vision_config=dict(hidden_size=64, intermediate_size=128, out_hidden_size=64, depth=1,
                           num_heads=4, num_position_embeddings=64), tie_word_embeddings=True)
    Qwen3_5ForConditionalGeneration(config).to(torch.bfloat16).save_pretrained(directory)
    tokenizer.save_pretrained(directory)


def smoke(source):
    torch.set_num_threads(2)
    tokenizer = AutoTokenizer.from_pretrained(source or qwen.BASE, revision=None if source else qwen.REVISION,
                                              trust_remote_code=False)
    rows = [{"key": task, "task": task, "messages": [{"role": "user", "content": text}], "codes": codes}
            for task, text, codes in [
                ("work", "Rate interest in experiment design.", "ABCDEFGHIJ"),
                ("fit", "Rate experience with experiments.", "ABCDEFGHIJ"),
                ("support", "Do controlled tests support experimentation?", "ABC"),
                ("evidence", "Choose A controlled test or B bookkeeping.", "AB")]]
    request = {"format": "jobagent-qlora-v1", "split": "dev", "eval": rows,
               "train": [dict(row, label=y) for row, y in zip(rows, [8, 7, 0, 0])]}
    with tempfile.TemporaryDirectory() as tmp:
        model, out = Path(tmp)/"tiny", Path(tmp)/"check"
        tiny(model, tokenizer)
        qwen.run(request, out, final=False, epochs=1, fixture=model)
        first = json.loads((out/"dev-results.json").read_bytes())
        assert first["lock"]["weights"]["joint"] != first["lock"]["weights"]["scores"]
        request.update(train=[], split="holdout", lock=first["lock"])
        qwen.run(request, out, final=True, epochs=1, fixture=model)
        last = json.loads((out/"holdout-results.json").read_bytes())
        assert first["methods"] == last["methods"] and not last["training"]
        try:
            qwen.tokenize(tokenizer, rows, False, 1)
        except ValueError as exc:
            assert "No text was truncated" in str(exc)
        else:
            raise AssertionError("Oversized input passed preflight.")
    print("Tiny synthetic CPU check passed. No personal performance claim.")


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("--tokenizer", help="Local Qwen3.5 tokenizer directory. Otherwise download the public tokenizer.")
    smoke(cli.parse_args().tokenizer)
