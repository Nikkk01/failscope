"""Tests for the synthetic CI history generator.

Helpers read the generated files back the way later steps will: XML through
parse_file, commits and answers from JSON. Assertions are about observable
output, not internal helpers (except _category_counts, whose rounding
rule is documented behaviour).
"""

import hashlib
import json
import random
import re

import pytest

from failscope.generate import MIN_COMMITS, MIN_TESTS, _category_counts, generate
from failscope.parse import parse_file


# --- helpers --------------------------------------------------------------

def file_hashes(root):
    """{relative path: sha256} for every file under root."""
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*")) if p.is_file()
    }


def load(out):
    """Read a generated dataset back.

    Returns (commits, truth, obs) where obs[commit_idx][attempt] is a
    {"classname::name": status} dict of what CI recorded.
    """
    commits = json.loads((out / "commits.json").read_text(encoding="utf-8"))
    truth = json.loads((out / "ground_truth.json").read_text(encoding="utf-8"))
    obs = {}
    for path in sorted((out / "runs").iterdir()):
        m = re.fullmatch(r"c(\d+)_a(\d+)\.xml", path.name)
        assert m, path.name
        results, warnings = parse_file(path)
        assert warnings == [], (path.name, warnings)
        obs.setdefault(int(m[1]), {})[int(m[2])] = {
            f"{r.classname}::{r.name}": r.status for r in results
        }
    return commits, truth, obs


def idx_of(commit_id):
    return None if commit_id is None else int(commit_id[1:])


def statuses(obs, key, idx):
    """All recorded statuses for one test on one commit (all attempts)."""
    return [run[key] for run in obs[idx].values() if key in run]


@pytest.fixture(scope="module")
def dataset(tmp_path_factory):
    """Default-size dataset for the development seed (1)."""
    out = tmp_path_factory.mktemp("seed1")
    generate(1, out)
    return out, *load(out)


# --- determinism ----------------------------------------------------------

def test_same_seed_is_byte_identical(tmp_path):
    generate(7, tmp_path / "a")
    generate(7, tmp_path / "b")
    assert file_hashes(tmp_path / "a") == file_hashes(tmp_path / "b")


def test_different_seeds_differ(tmp_path):
    generate(1, tmp_path / "a")
    generate(2, tmp_path / "b")
    assert file_hashes(tmp_path / "a") != file_hashes(tmp_path / "b")


def test_global_random_state_has_no_effect(tmp_path):
    random.seed(0)
    generate(5, tmp_path / "a")
    random.seed(12345)
    random.random()
    generate(5, tmp_path / "b")
    assert file_hashes(tmp_path / "a") == file_hashes(tmp_path / "b")


def test_regenerating_into_same_dir_matches_fresh_dir(tmp_path):
    # First fill the dir with a bigger dataset (more commits -> more files),
    # then regenerate a smaller one: no stale run files may survive.
    generate(3, tmp_path / "reuse", n_commits=40)
    generate(3, tmp_path / "reuse", n_commits=10)
    generate(3, tmp_path / "fresh", n_commits=10)
    assert file_hashes(tmp_path / "reuse") == file_hashes(tmp_path / "fresh")


# --- XML correctness ------------------------------------------------------

def test_xml_parses_cleanly_with_valid_fields(dataset):
    out, _, truth, _ = dataset
    for path in sorted((out / "runs").iterdir()):
        results, warnings = parse_file(path)
        assert warnings == []
        for r in results:
            assert f"{r.classname}::{r.name}" in truth["tests"]
            assert r.status in {"PASS", "FAIL", "SKIPPED"}
            assert r.duration_s is not None and 0 < r.duration_s <= 2.0


def test_xml_contains_no_ground_truth(dataset):
    out, *_ = dataset
    banned = ["STABLE", "FLAKY", "REGRESSED", "ALWAYS_FAILING",
              "fail_rate", "last_good", "inject", "fix "]
    for path in (out / "runs").iterdir():
        text = path.read_text(encoding="utf-8")
        for word in banned:
            assert word not in text, (path.name, word)


def test_some_runs_have_missing_and_skipped_tests(dataset):
    _, _, truth, obs = dataset
    all_keys = set(truth["tests"])
    runs = [run for by_attempt in obs.values() for run in by_attempt.values()]
    assert any(set(run) != all_keys for run in runs)          # missing
    assert any("SKIPPED" in run.values() for run in runs)    # skipped


# --- ground truth vs observations ----------------------------------------

def test_category_mix_matches_rounding_rule(dataset):
    _, _, truth, _ = dataset
    labels = [t["label"] for t in truth["tests"].values()]
    expected = {"STABLE": 30, "FLAKY": 8, "REGRESSED": 7, "ALWAYS_FAILING": 5}
    assert {k: labels.count(k) for k in expected} == expected


def test_stable_never_fails_and_always_failing_never_passes(dataset):
    _, _, truth, obs = dataset
    for key, t in truth["tests"].items():
        seen = {s for idx in obs for s in statuses(obs, key, idx)}
        if t["label"] == "STABLE":
            assert "FAIL" not in seen, key
        if t["label"] == "ALWAYS_FAILING":
            assert "PASS" not in seen, key


def test_regressed_observations_follow_window(dataset):
    _, _, truth, obs = dataset
    regressed = {k: t for k, t in truth["tests"].items() if t["label"] == "REGRESSED"}
    assert regressed
    for key, t in regressed.items():
        start, fix = idx_of(t["start"]), idx_of(t["fix"])
        for idx in obs:
            broken = idx >= start and (fix is None or idx < fix)
            for s in statuses(obs, key, idx):
                if s != "SKIPPED":
                    assert s == ("FAIL" if broken else "PASS"), (key, idx, s)


def test_regression_critical_commits_always_observed(dataset):
    _, _, truth, obs = dataset
    for key, t in truth["tests"].items():
        if t["label"] != "REGRESSED":
            continue
        start = idx_of(t["start"])
        assert idx_of(t["last_good"]) == start - 1
        critical = {start - 1: "PASS", start: "FAIL", start + 1: "FAIL"}
        if t["fix"]:
            critical[idx_of(t["fix"])] = "PASS"
        for idx, expected in critical.items():
            for attempt, run in obs[idx].items():
                assert run.get(key) == expected, (key, idx, attempt)


def test_flaky_failure_rate_matches_configured_rate(tmp_path):
    # Long history so each flaky test has hundreds of runs; with a fixed
    # seed this is deterministic, and 0.1 tolerance is ~4 standard errors.
    generate(11, tmp_path, n_commits=300, n_tests=20)
    _, truth, obs = load(tmp_path)
    flaky = {k: t for k, t in truth["tests"].items() if t["label"] == "FLAKY"}
    assert flaky
    for key, t in flaky.items():
        seen = [s for idx in obs for s in statuses(obs, key, idx) if s != "SKIPPED"]
        rate = seen.count("FAIL") / len(seen)
        assert 0.1 <= t["fail_rate"] <= 0.4
        assert abs(rate - t["fail_rate"]) < 0.1, (key, rate, t["fail_rate"])


def test_reruns_resample_flaky_tests(tmp_path):
    # MIXED commits (PASS and FAIL on the same commit) only exist if
    # each attempt draws its own flaky outcome.
    generate(11, tmp_path, n_commits=300, n_tests=20)
    _, truth, obs = load(tmp_path)
    mixed = 0
    for key, t in truth["tests"].items():
        if t["label"] == "FLAKY":
            for idx in obs:
                if {"PASS", "FAIL"} <= set(statuses(obs, key, idx)):
                    mixed += 1
    assert mixed > 0


def test_ground_truth_schema(dataset):
    _, _, truth, _ = dataset
    assert (truth["seed"], truth["n_commits"], truth["n_tests"]) == (1, 30, 50)
    for t in truth["tests"].values():
        assert set(t) == {"label", "fail_rate", "start", "last_good", "fix"}
        if t["label"] != "FLAKY":
            assert t["fail_rate"] is None
        if t["label"] != "REGRESSED":
            assert t["start"] is t["last_good"] is t["fix"] is None


# --- commits --------------------------------------------------------------

def test_commits_are_ordered_and_match_run_files(dataset):
    out, commits, _, obs = dataset
    assert [c["idx"] for c in commits] == list(range(1, 31))
    assert [c["id"] for c in commits] == [f"c{i:02d}" for i in range(1, 31)]
    assert len({c["sha"] for c in commits}) == 30
    assert all(re.fullmatch(r"[0-9a-f]{40}", c["sha"]) for c in commits)
    assert commits[0]["message"] == "baseline"
    assert sorted(obs) == list(range(1, 31))
    for idx, by_attempt in obs.items():
        assert sorted(by_attempt) == list(range(1, len(by_attempt) + 1))
    assert any(len(by_attempt) >= 2 for by_attempt in obs.values())


def test_commit_messages_match_injected_events(dataset):
    _, commits, truth, _ = dataset
    message = {c["id"]: c["message"] for c in commits}
    for key, t in truth["tests"].items():
        if t["label"] == "REGRESSED":
            module = key.split("::")[0].removeprefix("app.")
            assert f"inject bug in {module}" in message[t["start"]]
            if t["fix"]:
                assert f"fix {module}" in message[t["fix"]]


# --- edge cases and validation --------------------------------------------

@pytest.mark.parametrize("seed", range(25))
def test_smallest_dataset_has_valid_regression_windows(tmp_path, seed):
    # With 4 commits the window boundaries are as tight as they get.
    generate(seed, tmp_path, n_commits=MIN_COMMITS, n_tests=MIN_TESTS)
    _, truth, obs = load(tmp_path)
    labels = sorted(t["label"] for t in truth["tests"].values())
    assert labels == ["ALWAYS_FAILING", "FLAKY", "REGRESSED", "STABLE"]
    (reg,) = [t for t in truth["tests"].values() if t["label"] == "REGRESSED"]
    start, fix = idx_of(reg["start"]), idx_of(reg["fix"])
    assert 2 <= start <= MIN_COMMITS - 1
    if fix is None:
        assert start + 1 <= MIN_COMMITS
    else:
        assert start + 2 <= fix <= MIN_COMMITS


def test_both_fixed_and_unfixed_regressions_occur(tmp_path):
    generate(1, tmp_path, n_commits=30, n_tests=200)
    _, truth, _ = load(tmp_path)
    fixes = [t["fix"] for t in truth["tests"].values() if t["label"] == "REGRESSED"]
    assert any(f is None for f in fixes) and any(f is not None for f in fixes)


@pytest.mark.parametrize("n, expected", [
    (4, {"STABLE": 1, "FLAKY": 1, "REGRESSED": 1, "ALWAYS_FAILING": 1}),
    (10, {"STABLE": 6, "FLAKY": 2, "REGRESSED": 1, "ALWAYS_FAILING": 1}),
    (50, {"STABLE": 30, "FLAKY": 8, "REGRESSED": 7, "ALWAYS_FAILING": 5}),
])
def test_category_counts_rounding(n, expected):
    counts = _category_counts(n)
    assert counts == expected
    assert sum(counts.values()) == n


@pytest.mark.parametrize("kwargs, error", [
    ({"n_commits": MIN_COMMITS - 1}, ValueError),
    ({"n_tests": MIN_TESTS - 1}, ValueError),
    ({"n_commits": 0}, ValueError),
    ({"n_commits": 10.5}, TypeError),
    ({"n_tests": True}, TypeError),
])
def test_invalid_sizes_rejected(tmp_path, kwargs, error):
    with pytest.raises(error):
        generate(1, tmp_path, **kwargs)


def test_non_int_seed_rejected(tmp_path):
    with pytest.raises(TypeError):
        generate("1", tmp_path)


def test_out_dir_that_is_a_file_rejected(tmp_path):
    f = tmp_path / "file.txt"
    f.write_text("x")
    with pytest.raises(NotADirectoryError):
        generate(1, f)


def test_foreign_files_are_never_deleted(tmp_path):
    keep = tmp_path / "notes.txt"
    keep.write_text("important")
    with pytest.raises(FileExistsError):
        generate(1, tmp_path)
    assert keep.read_text() == "important"
    assert not (tmp_path / "runs").exists()


def test_foreign_file_inside_runs_is_never_deleted(tmp_path):
    generate(1, tmp_path, n_commits=5, n_tests=5)
    keep = tmp_path / "runs" / "my_report.xml"
    keep.write_text("<testsuite/>")
    with pytest.raises(FileExistsError):
        generate(1, tmp_path, n_commits=5, n_tests=5)
    assert keep.exists()


def test_creates_missing_parent_directories(tmp_path):
    out = tmp_path / "data" / "seed1"
    generate(1, out, n_commits=5, n_tests=5)
    assert (out / "ground_truth.json").is_file()
