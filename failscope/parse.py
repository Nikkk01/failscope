"""Parse JUnit XML files into TestResult records.

This module only reads files. It never touches the database; storing the
results is the ingest step's job.
"""

import math
import xml.etree.ElementTree as ET
from dataclasses import dataclass

# Higher number = worse outcome. Used to pick a winner between duplicates.
SEVERITY = {"SKIPPED": 0, "PASS": 1, "FAIL": 2, "ERROR": 3}


@dataclass
class TestResult:
    """One test case outcome from one JUnit file.

    status is one of "PASS", "FAIL", "ERROR", "SKIPPED".
    duration_s, message and details are None when the XML does not give them.
    """

    __test__ = False  # stop pytest from treating this class as a test suite

    classname: str
    name: str
    status: str
    duration_s: float | None
    message: str | None
    details: str | None


class ParseError(Exception):
    """A whole file could not be read or parsed."""

    def __init__(self, path, reason: str):
        self.path = path
        self.reason = reason
        super().__init__(f"{path}: {reason}")


def parse_file(path) -> tuple[list[TestResult], list[str]]:
    """Parse one JUnit XML file.

    Returns (results, warnings). results are in the order each test first
    appears in the file. Raises ParseError if the file is missing,
    unreadable, empty, malformed, or has an unexpected root element.
    """
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError as exc:
        raise ParseError(path, f"cannot read file: {exc.strerror or exc}") from exc

    if not data.strip():
        raise ParseError(path, "file is empty")

    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise ParseError(path, f"malformed XML: {exc}") from exc

    if root.tag not in ("testsuites", "testsuite"):
        raise ParseError(path, f"unexpected root element <{root.tag}>")

    warnings: list[str] = []
    # Key = (classname, name), the same identity as the test_cases table.
    # dicts keep insertion order, so output order is deterministic.
    by_key: dict[tuple[str, str], TestResult] = {}

    for position, case in enumerate(root.iter("testcase"), start=1):
        name = (case.get("name") or "").strip()
        if not name:
            warnings.append(f"testcase #{position} has no name; skipped")
            continue

        result = _to_result(case, name)
        key = (result.classname, result.name)
        old = by_key.get(key)
        if old is None:
            by_key[key] = result
            continue

        if SEVERITY[result.status] > SEVERITY[old.status]:
            by_key[key] = result
        kept = by_key[key].status
        warnings.append(
            f"duplicate testcase {result.classname}::{result.name} "
            f"({old.status} vs {result.status}); kept {kept}"
        )

    return list(by_key.values()), warnings


def _to_result(case: ET.Element, name: str) -> TestResult:
    """Turn one <testcase> element into a TestResult."""
    status, outcome = "PASS", None
    # If several outcome children exist, the worst one wins.
    for tag, tag_status in (("error", "ERROR"), ("failure", "FAIL"),
                            ("skipped", "SKIPPED")):
        outcome = case.find(tag)
        if outcome is not None:
            status = tag_status
            break

    message = details = None
    if outcome is not None:
        message = outcome.get("message")
        details = outcome.text.strip() if outcome.text and outcome.text.strip() else None

    return TestResult(
        classname=(case.get("classname") or "").strip(),
        name=name,
        status=status,
        duration_s=_parse_duration(case.get("time")),
        message=message,
        details=details,
    )


def _parse_duration(raw: str | None) -> float | None:
    """Return the time attribute as seconds, or None if missing or invalid."""
    if raw is None:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return value
