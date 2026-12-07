import hashlib
import json
import subprocess
import sys

import pytest

from failscope.cli import main
from failscope.generate import generate


def file_hashes(root):
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*")) if p.is_file()
    }


def test_generate_matches_library_call(tmp_path, capsys):
    code = main(["generate", "--seed", "4", "--out", str(tmp_path / "cli"),
                 "--commits", "8", "--tests", "10"])
    generate(4, tmp_path / "lib", n_commits=8, n_tests=10)
    assert code == 0
    assert file_hashes(tmp_path / "cli") == file_hashes(tmp_path / "lib")
    assert "generated seed 4" in capsys.readouterr().out


def test_default_out_is_data_seed_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["generate", "--seed", "2", "--commits", "5", "--tests", "5"]) == 0
    assert (tmp_path / "data" / "seed2" / "ground_truth.json").is_file()


def test_seed_is_required(capsys):
    with pytest.raises(SystemExit) as info:
        main(["generate"])
    assert info.value.code == 2
    assert "--seed" in capsys.readouterr().err


def test_non_integer_seed_is_usage_error():
    with pytest.raises(SystemExit) as info:
        main(["generate", "--seed", "abc"])
    assert info.value.code == 2


def test_no_command_is_usage_error():
    with pytest.raises(SystemExit) as info:
        main([])
    assert info.value.code == 2


def test_too_few_commits_reports_error_without_traceback(tmp_path, capsys):
    code = main(["generate", "--seed", "1", "--out", str(tmp_path), "--commits", "2"])
    err = capsys.readouterr().err
    assert code == 1
    assert err.startswith("failscope: error: n_commits must be >= 4")
    assert "Traceback" not in err


def test_refuses_folder_with_foreign_files(tmp_path, capsys):
    (tmp_path / "notes.txt").write_text("keep me")
    code = main(["generate", "--seed", "1", "--out", str(tmp_path)])
    assert code == 1
    assert "refusing to overwrite" in capsys.readouterr().err
    assert (tmp_path / "notes.txt").read_text() == "keep me"


def test_runs_as_module(tmp_path):
    # End to end through a real process, the way a user runs it.
    result = subprocess.run(
        [sys.executable, "-m", "failscope.cli", "generate", "--seed", "1",
         "--out", str(tmp_path / "out"), "--commits", "5", "--tests", "5"],
        capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "out" / "commits.json").is_file()


# --- ingest and history -----------------------------------------------------

def test_ingest_then_history(tmp_path, capsys):
    data, dbfile = tmp_path / "s1", tmp_path / "out" / "s1.db"
    assert main(["generate", "--seed", "1", "--out", str(data),
                 "--commits", "6", "--tests", "8"]) == 0
    assert main(["ingest", "--data", str(data), "--db", str(dbfile)]) == 0
    out = capsys.readouterr().out
    assert "commits: 6" in out and "already present: 0" in out

    assert main(["history", "--db", str(dbfile)]) == 0
    tests = capsys.readouterr().out.split()
    assert len(tests) == 8

    assert main(["history", "--db", str(dbfile), "--test", tests[0]]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 6
    assert lines[0].startswith("c01  ") and lines[0].rstrip().endswith("baseline")


def test_ingest_twice_reports_already_present(tmp_path, capsys):
    data, dbfile = tmp_path / "s1", tmp_path / "s1.db"
    main(["generate", "--seed", "1", "--out", str(data), "--commits", "5", "--tests", "5"])
    main(["ingest", "--data", str(data), "--db", str(dbfile)])
    capsys.readouterr()
    assert main(["ingest", "--data", str(data), "--db", str(dbfile)]) == 0
    assert "runs added: 0" in capsys.readouterr().out


def test_ingest_reports_skipped_files_on_stderr(tmp_path, capsys):
    data, dbfile = tmp_path / "s1", tmp_path / "s1.db"
    main(["generate", "--seed", "1", "--out", str(data), "--commits", "5", "--tests", "5"])
    (data / "runs" / "c02_a1.xml").write_text("<oops", encoding="utf-8")
    assert main(["ingest", "--data", str(data), "--db", str(dbfile)]) == 0
    assert "skipped runs/c02_a1.xml" in capsys.readouterr().err


def test_ingest_bad_folder_is_error(tmp_path, capsys):
    assert main(["ingest", "--data", str(tmp_path / "nope"),
                 "--db", str(tmp_path / "x.db")]) == 1
    assert "is not a directory" in capsys.readouterr().err


def test_history_missing_db_does_not_create_it(tmp_path, capsys):
    dbfile = tmp_path / "missing.db"
    assert main(["history", "--db", str(dbfile)]) == 1
    assert "not found" in capsys.readouterr().err
    assert not dbfile.exists()


def test_history_unknown_or_badly_formatted_test(tmp_path, capsys):
    data, dbfile = tmp_path / "s1", tmp_path / "s1.db"
    main(["generate", "--seed", "1", "--out", str(data), "--commits", "5", "--tests", "5"])
    main(["ingest", "--data", str(data), "--db", str(dbfile)])
    capsys.readouterr()
    assert main(["history", "--db", str(dbfile), "--test", "app.x::nope"]) == 1
    assert main(["history", "--db", str(dbfile), "--test", "no_separator"]) == 1
    err = capsys.readouterr().err
    assert "no results" in err and "CLASSNAME::NAME" in err


# --- analysis commands --------------------------------------------------------

@pytest.fixture
def ingested(tmp_path):
    data, dbfile = tmp_path / "demo", tmp_path / "f.db"
    assert main(["generate", "--seed", "1", "--out", str(data)]) == 0
    assert main(["ingest", str(data), "--db", str(dbfile)]) == 0
    return data, dbfile


def test_ingest_positional_or_option_but_not_both(tmp_path, capsys):
    data = tmp_path / "d"
    main(["generate", "--seed", "1", "--out", str(data), "--commits", "5", "--tests", "5"])
    assert main(["ingest", "--db", str(tmp_path / "x.db")]) == 1
    assert main(["ingest", str(data), "--data", str(tmp_path / "other"),
                 "--db", str(tmp_path / "x.db")]) == 1
    err = capsys.readouterr().err
    assert "missing history folder" in err and "give the history folder once" in err


def test_default_db_comes_from_environment(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FAILSCOPE_DB", str(tmp_path / "env.db"))
    data = tmp_path / "d"
    main(["generate", "--seed", "1", "--out", str(data), "--commits", "5", "--tests", "5"])
    assert main(["ingest", str(data)]) == 0
    assert (tmp_path / "env.db").is_file()
    assert main(["classify"]) == 0
    assert "Summary: 5 tests" in capsys.readouterr().out


def test_classify_and_analyze_alias(ingested, capsys):
    _, dbfile = ingested
    capsys.readouterr()
    assert main(["classify", "--db", str(dbfile)]) == 0
    a = capsys.readouterr().out
    assert main(["analyze", "--db", str(dbfile)]) == 0
    assert capsys.readouterr().out == a
    assert "Summary: 50 tests | 30 stable | 8 flaky | 7 regressed" in a


def test_classify_json(ingested, capsys):
    _, dbfile = ingested
    capsys.readouterr()
    assert main(["classify", "--db", str(dbfile), "--format", "json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["database"]["test_cases"] == 50
    assert len(data["tests"]) == 50


def test_report_to_file_in_markdown(ingested, tmp_path):
    _, dbfile = ingested
    out = tmp_path / "report.md"
    assert main(["report", "--db", str(dbfile), "--format", "markdown",
                 "--output", str(out)]) == 0
    text = out.read_text(encoding="utf-8")
    assert text.startswith("# FailScope report") and "## REGRESSED (7)" in text


def test_evaluate_text_and_json(ingested, capsys):
    data, dbfile = ingested
    capsys.readouterr()
    assert main(["evaluate", "--db", str(dbfile),
                 "--truth", str(data / "ground_truth.json")]) == 0
    assert "Confusion matrix" in capsys.readouterr().out
    assert main(["evaluate", "--db", str(dbfile), "--format", "json",
                 "--truth", str(data / "ground_truth.json")]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["scored"] == 50


def test_evaluate_requires_truth_and_existing_db(tmp_path, capsys):
    with pytest.raises(SystemExit) as info:
        main(["evaluate"])
    assert info.value.code == 2
    gt = tmp_path / "gt.json"
    gt.write_text('{"tests": {}}', encoding="utf-8")
    assert main(["evaluate", "--db", str(tmp_path / "none.db"), "--truth", str(gt)]) == 1


def test_experiment_json(capsys):
    assert main(["experiment", "--seeds", "1", "--commits", "10", "--tests", "8",
                 "--format", "json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["scored"] + data["excluded_not_enough_data"] == 8


def test_baseline_rules_flag(ingested, capsys):
    _, dbfile = ingested
    capsys.readouterr()
    main(["classify", "--db", str(dbfile), "--baseline-rules"])
    assert "8 flaky" not in capsys.readouterr().out.splitlines()[-1]
