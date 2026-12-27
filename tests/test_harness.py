"""Check that the local gate detects weakened tests and undetected mutants."""

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("harness_check", ROOT / "scripts/harness/check.py")
harness = importlib.util.module_from_spec(spec)
spec.loader.exec_module(harness)

TEST_SOURCE = """
def test_value():
    assert value() == 1
    with pytest.raises(ValueError):
        value(None)
"""


def test_unchanged_and_stronger_tests_are_accepted():
    stronger = TEST_SOURCE + "    assert value() != 2\n\ndef test_new():\n    assert True\n"
    assert list(harness.weakened_tests(TEST_SOURCE, TEST_SOURCE)) == []
    assert list(harness.weakened_tests(TEST_SOURCE, stronger)) == []


def test_removed_tests_and_assertions_are_reported():
    weaker = TEST_SOURCE.replace("    assert value() == 1\n", "")
    assert list(harness.weakened_tests(TEST_SOURCE, weaker)) == ["fewer assertions in test_value: 2 -> 1"]
    assert list(harness.weakened_tests(TEST_SOURCE, "")) == ["test removed or renamed: test_value"]


@pytest.mark.parametrize("marker", ["# type: " + "ignore", "# no" + "qa: F401", "@pytest.mark." + "skip"])
def test_only_added_suppressions_are_reported(marker):
    assert harness.suppressions("x = 1\n", f"x = 1\n{marker}\n") == [f"check suppressed: {marker}"]
    assert harness.suppressions(f"{marker}\n", f"y = 1\n{marker}\n") == []


@pytest.mark.parametrize(
    "path, protected",
    [
        (".github/workflows/ci.yml", True),
        ("scripts/harness/check.py", True),
        ("tests/conftest.py", True),
        ("ruff.toml", True),
        ("src/django_ninja_ulid/orm.py", False),
        ("tests/test_database.py", False),
    ],
)
def test_files_that_define_the_checks_are_protected(path, protected):
    assert bool(harness.PROTECTED.match(path)) is protected


def test_mutants_change_behavior_and_have_line_independent_names():
    source = "def pick(x):\n    if not x:\n        raise ValueError('empty')\n    return x == 1\n"
    mutants = harness.mutations(source, "m.py")
    assert set(mutants) == {
        "m.py:pick: if not x: [never]",
        "m.py:pick: if not x: [always]",
        "m.py:pick: not x [inverted]",
        "m.py:pick: raise ValueError('empty') [removed]",
        "m.py:pick: x == 1 [inverted]",
    }
    assert set(harness.mutations("\n\n" + source, "m.py")) == set(mutants)
    namespace = {}
    exec(mutants["m.py:pick: raise ValueError('empty') [removed]"], namespace)
    assert namespace["pick"](0) is False


def test_new_and_obsolete_survivors_are_separated():
    known = {"known": "gap", "now detected": "gap", "gone": "gap"}
    mutants = {"known", "new", "now detected"}
    assert harness.compare_survivors(["known", "new"], mutants, known) == (["new"], ["gone", "now detected"])


@pytest.mark.parametrize(
    "statuses, expected",
    [
        (["passed", "passed"], ("passed", 0)),
        (["passed", "review"], ("review", 2)),
        (["review", "failed"], ("failed", 1)),
        (["passed", "skipped"], ("failed", 1)),
    ],
)
def test_verdict_uses_the_most_severe_status(statuses, expected):
    assert harness.verdict([{"status": status} for status in statuses]) == expected
