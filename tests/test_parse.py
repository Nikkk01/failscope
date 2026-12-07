import os
import sys

import pytest

from failscope.parse import ParseError, TestResult, parse_file


def write(tmp_path, text, name="report.xml"):
    """Write an XML string to a temp file and return its path."""
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def one_case(tmp_path, inner):
    """Parse a file holding a single <testcase> and return that result."""
    path = write(tmp_path, f"<testsuite>{inner}</testsuite>")
    results, warnings = parse_file(path)
    assert warnings == []
    assert len(results) == 1
    return results[0]


# --- statuses -------------------------------------------------------------

def test_pass(tmp_path):
    r = one_case(tmp_path, '<testcase classname="pkg.A" name="t1" time="0.5"/>')
    assert r == TestResult("pkg.A", "t1", "PASS", 0.5, None, None)


def test_fail_keeps_message_and_details(tmp_path):
    r = one_case(
        tmp_path,
        '<testcase classname="pkg.A" name="t1" time="1.0">'
        '<failure message="expected 2, got 3">Traceback line 1\nline 2</failure>'
        "</testcase>",
    )
    assert r.status == "FAIL"
    assert r.message == "expected 2, got 3"
    assert r.details == "Traceback line 1\nline 2"


def test_error_keeps_message_and_details(tmp_path):
    r = one_case(
        tmp_path,
        '<testcase classname="pkg.A" name="t1">'
        '<error message="KeyError">stack</error></testcase>',
    )
    assert (r.status, r.message, r.details) == ("ERROR", "KeyError", "stack")


def test_skipped_keeps_message(tmp_path):
    r = one_case(
        tmp_path,
        '<testcase classname="pkg.A" name="t1">'
        '<skipped message="needs network"/></testcase>',
    )
    assert (r.status, r.message, r.details) == ("SKIPPED", "needs network", None)


# --- file structure -------------------------------------------------------

def test_testsuites_root_with_several_suites(tmp_path):
    path = write(
        tmp_path,
        "<testsuites>"
        '<testsuite name="s1"><testcase classname="A" name="t1"/></testsuite>'
        '<testsuite name="s2"><testcase classname="B" name="t2"/></testsuite>'
        "</testsuites>",
    )
    results, warnings = parse_file(path)
    assert [(r.classname, r.name) for r in results] == [("A", "t1"), ("B", "t2")]
    assert warnings == []


def test_single_testsuite_root(tmp_path):
    path = write(tmp_path, '<testsuite><testcase classname="A" name="t1"/></testsuite>')
    results, _ = parse_file(path)
    assert [r.name for r in results] == ["t1"]


def test_nested_testsuites_are_found(tmp_path):
    path = write(
        tmp_path,
        "<testsuites><testsuite><testsuite>"
        '<testcase classname="Deep" name="t1"/>'
        "</testsuite></testsuite></testsuites>",
    )
    results, _ = parse_file(path)
    assert [(r.classname, r.name) for r in results] == [("Deep", "t1")]


def test_unexpected_root_raises(tmp_path):
    path = write(tmp_path, "<html><body/></html>")
    with pytest.raises(ParseError, match="unexpected root"):
        parse_file(path)


# --- duration -------------------------------------------------------------

def test_missing_duration_is_none(tmp_path):
    r = one_case(tmp_path, '<testcase classname="A" name="t1"/>')
    assert r.duration_s is None


@pytest.mark.parametrize("bad", ["abc", "", "nan", "inf", "-1"])
def test_invalid_duration_is_none(tmp_path, bad):
    r = one_case(tmp_path, f'<testcase classname="A" name="t1" time="{bad}"/>')
    assert r.duration_s is None


# --- file-level errors ----------------------------------------------------

def test_malformed_xml_raises(tmp_path):
    path = write(tmp_path, "<testsuite><testcase name='t1'>")
    with pytest.raises(ParseError, match="malformed XML") as info:
        parse_file(path)
    assert info.value.path == path
    assert info.value.__cause__ is not None  # original error is kept


def test_empty_file_raises(tmp_path):
    path = write(tmp_path, "   \n")
    with pytest.raises(ParseError, match="empty"):
        parse_file(path)


def test_missing_file_raises(tmp_path):
    path = tmp_path / "nope.xml"
    with pytest.raises(ParseError, match="cannot read") as info:
        parse_file(path)
    assert isinstance(info.value.__cause__, FileNotFoundError)


def test_directory_instead_of_file_raises(tmp_path):
    with pytest.raises(ParseError, match="cannot read"):
        parse_file(tmp_path)


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="chmod does not block reads on Windows or for root",
)
def test_unreadable_file_raises(tmp_path):
    path = write(tmp_path, '<testsuite><testcase name="t1"/></testsuite>')
    path.chmod(0)
    try:
        with pytest.raises(ParseError, match="cannot read"):
            parse_file(path)
    finally:
        path.chmod(0o644)


# --- bad testcases inside a good file -------------------------------------

def test_missing_name_is_skipped_with_warning(tmp_path):
    path = write(
        tmp_path,
        "<testsuite>"
        '<testcase classname="A" name="good1"/>'
        '<testcase classname="A"/>'
        '<testcase classname="A" name="   "/>'
        '<testcase classname="A" name="good2"><failure message="x"/></testcase>'
        "</testsuite>",
    )
    results, warnings = parse_file(path)
    assert [(r.name, r.status) for r in results] == [("good1", "PASS"), ("good2", "FAIL")]
    assert warnings == [
        "testcase #2 has no name; skipped",
        "testcase #3 has no name; skipped",
    ]


def test_missing_classname_becomes_empty_string(tmp_path):
    r = one_case(tmp_path, '<testcase name="t1"/>')
    assert r.classname == ""


# --- duplicates -----------------------------------------------------------

def test_duplicate_keeps_worse_outcome(tmp_path):
    path = write(
        tmp_path,
        "<testsuite>"
        '<testcase classname="A" name="t1" time="1"/>'
        '<testcase classname="A" name="t1" time="2"><failure message="boom"/></testcase>'
        "</testsuite>",
    )
    results, warnings = parse_file(path)
    assert len(results) == 1
    assert (results[0].status, results[0].message, results[0].duration_s) == ("FAIL", "boom", 2.0)
    assert warnings == ["duplicate testcase A::t1 (PASS vs FAIL); kept FAIL"]


def test_duplicate_never_hides_failure_behind_later_pass(tmp_path):
    path = write(
        tmp_path,
        "<testsuite>"
        '<testcase classname="A" name="t1"><error message="e"/></testcase>'
        '<testcase classname="A" name="t1"/>'
        "</testsuite>",
    )
    results, warnings = parse_file(path)
    assert results[0].status == "ERROR"
    assert warnings == ["duplicate testcase A::t1 (ERROR vs PASS); kept ERROR"]


def test_duplicate_equal_severity_keeps_first(tmp_path):
    path = write(
        tmp_path,
        "<testsuite>"
        '<testcase classname="A" name="t1"><failure message="first"/></testcase>'
        '<testcase classname="A" name="t1"><failure message="second"/></testcase>'
        "</testsuite>",
    )
    results, warnings = parse_file(path)
    assert results[0].message == "first"
    assert warnings == ["duplicate testcase A::t1 (FAIL vs FAIL); kept FAIL"]


def test_same_name_in_different_classes_is_not_a_duplicate(tmp_path):
    path = write(
        tmp_path,
        "<testsuite>"
        '<testcase classname="A" name="t1"/>'
        '<testcase classname="B" name="t1"/>'
        "</testsuite>",
    )
    results, warnings = parse_file(path)
    assert [(r.classname, r.name) for r in results] == [("A", "t1"), ("B", "t1")]
    assert warnings == []
