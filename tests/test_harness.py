"""Check that the local gate detects weakened tests and undetected mutants."""

import importlib.util
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("harness_check", ROOT / "scripts/harness/check.py")
harness = importlib.util.module_from_spec(spec)
spec.loader.exec_module(harness)

TEST_SOURCE = """
from math import floor

LIMIT = 3

@pytest.mark.parametrize("fields", [[], None])
def test_value(fields):
    for number in range(4096):
        assert floor(number) == number
"""


def reasons(path, before, after):
    return list(harness.review_reasons(path, before, after))


@pytest.mark.parametrize(
    "after",
    [
        TEST_SOURCE,
        TEST_SOURCE.replace("LIMIT = 3", "LIMIT = 3  # Comment."),
        TEST_SOURCE.replace("import floor", "import ceil, floor"),
        TEST_SOURCE + "OTHER = 4\n\ndef test_new():\n    assert OTHER == 4\n",
    ],
)
def test_new_tests_and_layout_changes_need_no_review(after):
    assert reasons("tests/test_a.py", TEST_SOURCE, after) == []


@pytest.mark.parametrize(
    "after, expected",
    [
        (TEST_SOURCE.replace("[[], None]", "[None]"), "changed or removed: test_value"),
        (TEST_SOURCE.replace("4096", "1"), "changed or removed: test_value"),
        (TEST_SOURCE.replace("LIMIT = 3", "LIMIT = 0"), "changed or removed: LIMIT"),
        (TEST_SOURCE + "def test_value():\n    pass\n", "redefined: test_value"),
        (TEST_SOURCE + "del test_value\n", "redefined: test_value"),
        (TEST_SOURCE + "pytestmark = []\n", "whole file: pytestmark"),
        (TEST_SOURCE + "@pytest.fixture(autouse=True)\ndef patch():\n    pass\n", "whole file"),
    ],
)
def test_edits_that_can_weaken_existing_tests_need_review(after, expected):
    assert any(expected in reason for reason in reasons("tests/test_a.py", TEST_SOURCE, after))


def test_removed_test_files_and_type_assertions_need_review():
    assert reasons("tests/test_a.py", TEST_SOURCE, None) == ["test file removed or renamed"]
    before = "def check(item):\n    assert_type(item.id, ULID)\n    return item\n"
    after = "def check(item):\n    return item\n"
    assert reasons("tests/typing/a.py", before, after) == ["existing test code changed or removed: check"]


@pytest.mark.parametrize(
    "line",
    [
        "x = 1  # type: " + "ignore",
        "import os  # no" + "qa: F401",
        "@pytest.mark." + "skip\ndef f(): ...",
        "from pytest import mark\n@mark." + "skipif(True)\ndef f(): ...",
        "from pytest import " + "xfail as later",
    ],
)
def test_only_added_suppressions_are_reported(line):
    assert any("suppressed" in reason for reason in reasons("src/a.py", "y = 1\n", f"y = 1\n{line}\n"))
    assert reasons("src/a.py", f"{line}\n", f"{line}\ny = 1\n") == []


def test_package_code_that_refers_to_pytest_needs_review():
    assert reasons("src/a.py", "x = 1\n", "import sys\nx = 'pytest' in sys.modules\n")


@pytest.mark.parametrize(
    "path, protected",
    [
        (".github/workflows/ci.yml", True),
        ("scripts/harness/check.py", True),
        ("conftest.py", True),
        ("tests/conftest.py", True),
        (".gitignore", True),
        ("ruff.toml", True),
        ("tests/pyproject.toml", True),
        ("pyproject.toml", False),
        ("src/django_ninja_ulid/orm.py", False),
        ("tests/test_database.py", False),
    ],
)
def test_files_that_define_the_checks_are_protected(path, protected):
    assert bool(harness.PROTECTED.match(path)) is protected


def test_isolated_processes_import_the_mutated_copy(tmp_path):
    package = tmp_path / "copy/src/django_ninja_ulid"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("MUTATED = True\n")
    python = harness.make_environment(tmp_path / "env", tmp_path / "copy")
    code = "import django_ninja_ulid, pydantic; print(django_ninja_ulid.MUTATED)"
    output = subprocess.run([python, "-I", "-c", code], capture_output=True, text=True)
    assert output.stdout == "True\n", output.stderr
    assert harness.imports_copy(python, tmp_path / "copy")
    assert not harness.imports_copy(python, tmp_path / "elsewhere")


def test_mutant_names_do_not_depend_on_error_messages():
    source = "def f(x):\n    if x:\n        raise ValueError('old')\n"
    assert set(harness.mutations(source, "m.py")) == set(harness.mutations(source.replace("old", "new"), "m.py"))


def test_base_branch_tests_that_fail_or_disappear_are_reported(tmp_path):
    report = tmp_path / "report.xml"
    report.write_text(
        "<testsuites><testsuite>"
        "<testcase classname='t' name='ok'/><testcase classname='t' name='gone'/>"
        "<testcase classname='t' name='bad'><failure/></testcase>"
        "<testcase classname='t' name='broken'><error/></testcase>"
        "<testcase classname='t' name='skipped'><skipped/></testcase>"
        "</testsuite></testsuites>"
    )
    passed, failed = harness.outcomes(report)
    assert (passed, failed) == ({"t::ok", "t::gone"}, {"t::bad", "t::broken"})
    assert harness.compare_with_base(passed, set(), passed | {"t::new"}) == []
    assert harness.compare_with_base(passed, failed, {"t::ok"}) == [
        "base branch test fails with this change: t::bad",
        "base branch test fails with this change: t::broken",
        "base branch test no longer runs or passes: t::gone",
    ]


def test_mutants_change_behavior_and_have_line_independent_names():
    source = "def pick(x):\n    if not x:\n        raise ValueError('empty')\n    return x == 1\n"
    mutants = harness.mutations(source, "m.py")
    assert set(mutants) == {
        "m.py:pick: if not x: [never]",
        "m.py:pick: if not x: [always]",
        "m.py:pick: not x [inverted]",
        "m.py:pick: raise ValueError(...) when not x [removed]",
        "m.py:pick: x == 1 [inverted]",
    }
    assert set(harness.mutations("\n\n" + source, "m.py")) == set(mutants)
    namespace = {}
    exec(mutants["m.py:pick: raise ValueError(...) when not x [removed]"], namespace)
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
