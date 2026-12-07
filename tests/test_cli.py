import hashlib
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
