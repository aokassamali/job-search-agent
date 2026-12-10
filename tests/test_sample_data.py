import csv
import json


def test_sample_labels_cover_the_postings(postings, sample_data):
    with (sample_data / "eval" / "labels.csv").open(encoding="utf-8", newline="") as labels_file:
        labels = list(csv.DictReader(labels_file))

    assert {label["url"] for label in labels} == {posting["url"] for posting in postings}
    assert {label["track"] for label in labels if label["action"] == "apply"} == {"da", "ds", "mle"}


def test_config_refers_to_each_sample_rubric(sample_data):
    config_path = sample_data.parent / "config.yaml"
    config = json.loads(config_path.read_text(encoding="utf-8"))

    assert set(config["tracks"]) == {"da", "ds", "mle", "biz"}
    for track in config["tracks"].values():
        assert track["title_query"]
        assert (sample_data / track["rubric"]).is_file()
