"""The harness's fixed datasets: DRB is read and sampled reproducibly, and a dataset is never
changed silently in LangSmith."""

import json
from types import SimpleNamespace

import pytest
from langsmith.utils import LangSmithNotFoundError

from contextforge.evals.harness.datasets import (
    DatasetChanged,
    DatasetIncomplete,
    push,
    sha256,
    to_jsonl,
)
from contextforge.evals.harness.drb import load_drb, sample_drb


def _write(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def test_drb_joins_files_reads_literals_and_samples_one_task_per_topic(tmp_path):
    topics = ["Games", "Games", "Health", "Law", "Art"]
    _write(
        tmp_path / "query.jsonl",
        [{"id": i, "topic": t, "language": "en", "prompt": f"q{i}"} for i, t in enumerate(topics)]
        + [{"id": 9, "topic": "Food", "language": "zh", "prompt": "中文"}],
    )
    _write(tmp_path / "reference.jsonl", [{"id": str(i), "article": f"ref{i}"} for i in range(10)])
    _write(
        tmp_path / "criteria.jsonl",
        [
            {
                "id": i,
                "dimension_weight": "{'insight': 0.6, 'readability': 0.4}",
                "criterions": "{'insight': [{'criterion': 'c', 'weight': 1.0}]}",
            }
            for i in range(10)
        ],
    )

    tasks = load_drb(tmp_path)
    chosen = sample_drb(tasks, 3, seed=42)

    assert tasks[0].reference_report == "ref0"
    assert tasks[0].dimension_weights == {"insight": 0.6, "readability": 0.4}
    assert len({t.topic for t in chosen}) == 3
    assert all(t.language == "en" for t in chosen)
    assert sample_drb(tasks, 3, seed=42) == chosen
    with pytest.raises(ValueError):
        sample_drb(tasks, 5, seed=42)  # only 4 English topics


class FakeLangSmith:
    def __init__(self, fail_examples=False):
        self.datasets, self.examples, self.tags = {}, [], []
        self.fail_examples = fail_examples

    def has_dataset(self, *, dataset_name):
        return dataset_name in self.datasets

    def read_dataset(self, *, dataset_name):
        dataset = self.datasets[dataset_name]
        dataset.example_count = len(self.examples)
        return dataset

    def create_dataset(self, name, *, description, metadata):
        self.datasets[name] = SimpleNamespace(id=name, metadata=metadata, example_count=0)
        return self.datasets[name]

    def delete_dataset(self, *, dataset_name):
        del self.datasets[dataset_name]
        self.examples, self.tags = [], []

    def create_examples(self, *, dataset_id, examples):
        if self.fail_examples:
            raise ConnectionError("network dropped")
        self.examples.extend(examples)

    def read_dataset_version(self, *, dataset_id, tag):
        if not any(t == tag for t, _ in self.tags):
            raise LangSmithNotFoundError("Dataset version not found")
        return SimpleNamespace(tags=[tag])

    def list_dataset_versions(self, *, dataset_id):
        return [SimpleNamespace(as_of=1), SimpleNamespace(as_of=2)]

    def update_dataset_tag(self, *, dataset_id, as_of, tag):
        self.tags.append((tag, as_of))


def test_a_dataset_is_created_once_and_a_changed_one_is_refused():
    client = FakeLangSmith()
    examples = [{"inputs": {"question": "q"}, "outputs": {"answer": "a"}, "metadata": {}}]
    meta = {"sha256": sha256(to_jsonl(examples)), "examples": 1}

    assert push(client, "cf-x", examples, meta) is True
    assert push(client, "cf-x", examples, meta) is False
    assert client.examples == examples and client.tags == [("v1", 2)]
    with pytest.raises(DatasetChanged):
        push(client, "cf-x", examples, {"sha256": "different"})


def test_a_push_that_stopped_halfway_is_reported_incomplete_not_unchanged():
    client = FakeLangSmith(fail_examples=True)
    examples = [{"inputs": {"question": "q"}, "outputs": {"answer": "a"}, "metadata": {}}]
    meta = {"sha256": sha256(to_jsonl(examples)), "examples": 1}
    with pytest.raises(ConnectionError):
        push(client, "cf-x", examples, meta)

    client.fail_examples = False
    with pytest.raises(DatasetIncomplete, match="0 of 1 examples"):
        push(client, "cf-x", examples, meta)
    assert push(client, "cf-x", examples, meta, recreate=True) is True
    assert push(client, "cf-x", examples, meta) is False


def test_a_new_handmade_edition_is_found_by_its_file_name(tmp_path):
    from contextforge.evals.harness.datasets import handmade_names

    for name in ("cf-handmade.jsonl", "cf-handmade-2.jsonl", "cf-frames-dev-20.jsonl"):
        (tmp_path / name).write_text("{}\n", encoding="utf-8")

    assert handmade_names(tmp_path) == ["cf-handmade", "cf-handmade-2"]
