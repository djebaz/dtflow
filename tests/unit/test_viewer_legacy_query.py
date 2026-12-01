"""A viewer.json written before the adherence → fidelity rename keeps its other saved preferences."""

import json

from dtflow.persistence.viewer import load_viewer


def test_old_query_key_is_ignored_without_dropping_the_other_preferences(tmp_path):
    document = {
        "schema": "dtflow.viewer",
        "version": 1,
        "mode": "Analysis",
        "query": {"adherence": "rated", "quality": "5", "prompt": "portrait"},
        "analysis": {"family": "flux_1", "minimum": 7},
    }
    (tmp_path / "viewer.json").write_text(json.dumps(document), encoding="utf-8")
    loaded = load_viewer(tmp_path)
    assert loaded["mode"] == "Analysis" and loaded["analysis"] == {"family": "flux_1", "minimum": 7}
    assert loaded["query"] == {"quality": "5", "prompt": "portrait"}


def test_invalid_query_values_still_reset_the_file(tmp_path):
    document = {"schema": "dtflow.viewer", "version": 1, "query": {"fidelity": "not-a-rating"}}
    (tmp_path / "viewer.json").write_text(json.dumps(document), encoding="utf-8")
    assert load_viewer(tmp_path) == {}
