"""Run every local gate for a change and report one verdict.

    uv run --locked --extra orm python scripts/harness/check.py

Exit codes: 0 = passed, 1 = a check failed, 2 = passed, but a person must review
the change because it touches the checks themselves or existing tests, or because
tests from the base branch no longer pass.

Results are also written to local-checks/harness.json. The script only reads the
repository; mutants run in a temporary copy.
"""

import argparse
import ast
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import venv
import xml.etree.ElementTree as ET
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = "src/django_ninja_ulid"
STEP_TIMEOUT = 300
MIN_MUTANT_TIMEOUT = 30
PYTEST = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]

# Mutants the test suite does not detect, with the reason each is tolerated.
# Remove an entry once a test detects it. Adding one needs human review.
KNOWN_SURVIVORS = {
    "orm.py:related_ids: if isinstance(value, models.Manager): [never]": "gap: Ninja converts managers to lists first; direct use is untested",
    "orm.py:related_ids: if isinstance(value, models.QuerySet): [never]": "gap: Ninja converts querysets to lists first; direct use is untested",
    "orm.py:_ulid_target: if isinstance(target, models.CompositePrimaryKey): [never]": "gap: relation to a composite key is untested; Django's checks also reject it",
    "orm.py:_ulid_target: raise ValueError(...) when isinstance(target, models.CompositePrimaryKey) [removed]": "gap: relation to a composite key is untested; Django's checks also reject it",
    "orm.py:create_ulid_response_schema: str(field.help_text) if field.help_text else None [always]": "gap: the description for an empty help_text is untested",
    "orm.py:create_ulid_response_schema: field.attname if field.is_relation else None [always]": "gap: a ULIDField subclass with its own attname is untested",
    "_types.py:<module>: when_used='always' [removed]": "equivalent: 'always' is Pydantic's default",
}

# Files that decide what is checked. The root pyproject.toml is compared by content.
PROTECTED = re.compile(
    r"\.github/workflows/|scripts/harness/|scripts/(check_\w+|ci_matrix|run_matrix)\.py$|ci-matrix\.json$"
    r"|(.*/)?(conftest\.py|\.gitignore|\.ignore|\.?ruff\.toml|\.?mypy\.ini|\.?pytest\.(ini|toml)|setup\.cfg|tox\.ini)$"
    r"|.+/pyproject\.toml$"
)
SUPPRESSION_COMMENT = re.compile(r"#\s*(type:\s*ignore|noqa|ruff:|mypy:|pyright:|pragma:\s*no cover)", re.I)
SUPPRESSION_NAMES = {"skip", "skipif", "skipIf", "skipUnless", "SkipTest", "xfail", "importorskip", "no_type_check"}
# Module-level names that change how pytest runs a file.
PYTEST_NAMES = {"pytestmark", "pytest_plugins", "collect_ignore", "collect_ignore_glob", "__test__"}
INVERSE = {
    ast.Eq: ast.NotEq, ast.NotEq: ast.Eq, ast.Is: ast.IsNot,
    ast.IsNot: ast.Is, ast.In: ast.NotIn, ast.NotIn: ast.In,
}
MUTATED_KEYWORDS = {
    "alias", "validation_alias", "serialization_alias",
    "description", "mode", "title", "when_used",
}


def result(name, status, details=(), started=None):
    seconds = round(time.monotonic() - started, 1) if started else 0.0
    return {"name": name, "status": status, "seconds": seconds, "details": list(details)}


def run_command(name, command):
    started = time.monotonic()
    try:
        process = subprocess.run(
            command, cwd=ROOT, encoding="utf-8", errors="replace", capture_output=True, timeout=STEP_TIMEOUT
        )
    except subprocess.TimeoutExpired:
        return result(name, "failed", [f"timed out after {STEP_TIMEOUT}s"], started)
    if process.returncode:
        output = (process.stdout + process.stderr).strip().splitlines()
        return result(name, "failed", output[-40:], started)
    return result(name, "passed", started=started)


# --- Weakened checks -------------------------------------------------------


def git(*args):
    return subprocess.run(
        ["git", *args], cwd=ROOT, encoding="utf-8", capture_output=True, check=True
    ).stdout


def bound_names(statement):
    """Names that a module-level statement defines, deletes, or imports."""
    if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return {statement.name}
    if isinstance(statement, (ast.Import, ast.ImportFrom)):
        return {alias.asname or alias.name.split(".")[0] for alias in statement.names}
    return {
        node.id
        for node in ast.walk(statement)
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load)
    }


def statements(source):
    """Return module-level statements by content, ignoring comments and layout.

    Imports are split by name, so adding a name to an import is not a change.
    """
    parts = {}
    for node in ast.parse(source).body:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            continue  # Docstring.
        if isinstance(node, ast.Import):
            nodes = [ast.Import([alias]) for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            nodes = [ast.ImportFrom(node.module, [alias], node.level) for alias in node.names]
        else:
            nodes = [node]
        for part in nodes:
            parts.setdefault(ast.dump(part), []).append(part)
    return parts


def changed_tests(before, after):
    """Report edits to existing test code. Purely new tests are not reported.

    Whether an edit weakens a test cannot be decided by counting assertions: a
    smaller range or one parametrize case less keeps the count. A person decides.
    """
    old, new = statements(before), statements(after)
    kept = set()
    for key, nodes in old.items():
        names = set().union(*map(bound_names, nodes))
        if len(new.get(key, [])) < len(nodes):
            label = ", ".join(sorted(names)) or ast.unparse(nodes[0]).splitlines()[0]
            yield f"existing test code changed or removed: {label}"
        else:
            kept |= names
    for key, nodes in new.items():
        for node in nodes[len(old.get(key, [])):]:
            names = bound_names(node)
            if names & kept:
                yield f"existing name redefined: {', '.join(sorted(names & kept))}"
            definition = isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Import, ast.ImportFrom)
            )
            if names & PYTEST_NAMES or not (definition or names) or "autouse" in key:
                yield f"affects the whole file: {ast.unparse(node).splitlines()[0]}"


def suppressions(before, after):
    added = Counter(after.splitlines()) - Counter(before.splitlines())
    for line in added:
        if SUPPRESSION_COMMENT.search(line):
            yield f"check suppressed: {line.strip()}"

    def used(source):
        names = Counter()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Attribute):
                names[node.attr] += 1
            elif isinstance(node, ast.alias):
                names[node.name] += 1
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                names[node.value] += 1
        return Counter({name: names[name] for name in SUPPRESSION_NAMES if names[name]})

    for name in sorted(used(after) - used(before)):
        yield f"check suppressed: {name}"


def tool_settings(source):
    tools = tomllib.loads(source).get("tool", {}) if source else {}
    return {name: tools.get(name) for name in ("ruff", "mypy", "pytest")}


def review_reasons(path, before, after):
    """Say why a person must look at one file. None means the file does not exist."""
    if PROTECTED.match(path):
        yield "changes the checks themselves"
    if path == "pyproject.toml" and tool_settings(before) != tool_settings(after):
        yield "ruff, mypy, or pytest settings changed"
    in_tests = path.startswith("tests/")
    if in_tests and before is not None and after is None:
        yield "test file removed or renamed"
    elif in_tests and before is not None and not path.endswith(".py"):
        yield "existing test data changed"
    elif path.endswith(".py") and after is not None:
        if in_tests and before is not None:
            yield from changed_tests(before, after)
        if not path.startswith("scripts/harness/"):
            yield from suppressions(before or "", after)
        if path.startswith("src/") and "pytest" in after.lower() and "pytest" not in (before or "").lower():
            yield "package code refers to pytest"


def check_weakening(base):
    started = time.monotonic()
    try:
        commit = git("merge-base", base, "HEAD").strip()
        changed = git("diff", "--name-only", "--no-renames", "-z", commit).split("\0")
        changed += git("ls-files", "--others", "--exclude-standard", "-z").split("\0")
        existing = set(git("ls-tree", "-r", "--name-only", "-z", commit).split("\0"))
        findings = []
        for path in sorted(set(filter(None, changed))):
            before = after = None
            if path.endswith((".py", ".toml")):
                before = git("show", f"{commit}:{path}").removeprefix("\ufeff") if path in existing else None
                after = (ROOT / path).read_text(encoding="utf-8-sig") if (ROOT / path).is_file() else None
            else:  # Only existence matters, and the content may be binary.
                before = "" if path in existing else None
                after = "" if (ROOT / path).is_file() else None
            findings += [f"{path}: {reason}" for reason in review_reasons(path, before, after)]
    except (subprocess.CalledProcessError, SyntaxError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        message = getattr(error, "stderr", None) or str(error)
        return result("weakening", "failed", [message.strip()], started)
    return result("weakening", "review" if findings else "passed", findings, started)


# --- Isolated copies -------------------------------------------------------


def copy_repository(destination, prefix=""):
    for name in git("ls-files", "--cached", "--others", "--exclude-standard", "-z").split("\0"):
        if name and name.startswith(prefix) and (ROOT / name).is_file():
            target = destination / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, target)


def make_environment(folder, copy):
    """Create an environment that imports the package from the copy.

    PYTHONPATH is not enough: tests that start `python -I` ignore it and would
    import the unmodified package installed in the current environment.
    """
    venv.EnvBuilder(symlinks=os.name != "nt", with_pip=False).create(folder)
    python = folder / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    packages = next(folder.glob("[Ll]ib/**/site-packages"))
    # Search paths listed here are not scanned for .pth files, so an editable
    # installation of the package cannot take precedence over the copy.
    installed = [path for path in sys.path if Path(path).name in {"site-packages", "dist-packages"}]
    paths = [str(copy / "src"), *installed]
    (packages / "harness.pth").write_text("\n".join(paths) + "\n", encoding="utf-8")
    return python


def test_environment():
    environment = {name: value for name, value in os.environ.items() if name != "PYTHONPATH"}
    # Mutants share one machine, so never point them at one shared server.
    return {**environment, "PYTHONDONTWRITEBYTECODE": "1", "ULID_TEST_DATABASE": "sqlite"}


def imports_copy(python, copy):
    """Check the import that isolated test processes see."""
    code = "import django_ninja_ulid as package; print(package.__file__)"
    process = subprocess.run(
        [str(python), "-I", "-c", code], encoding="utf-8", capture_output=True
    )
    return process.returncode == 0 and Path(process.stdout.strip()).is_relative_to(copy)


# --- Tests from the base branch ---------------------------------------------


def outcomes(report):
    """Split the tests in a JUnit report into (passed, failed) names."""
    passed, failed = set(), set()
    for case in ET.parse(report).getroot().iter("testcase"):
        name = f"{case.get('classname')}::{case.get('name')}"
        if case.find("failure") is not None or case.find("error") is not None:
            failed.add(name)
        elif case.find("skipped") is None:
            passed.add(name)
    return passed, failed


def compare_with_base(base_passed, base_failed, passed):
    """Explain which guarantees of the base branch's tests the change loses."""
    reasons = [f"base branch test fails with this change: {name}" for name in sorted(base_failed)]
    missing = sorted(base_passed - passed)
    return reasons + [f"base branch test no longer runs or passes: {name}" for name in missing]


def check_base_tests(base, report):
    """Run the base branch's tests against the changed package.

    The change cannot weaken these tests, however it edits its own. A failure can
    also be an intended change of behavior, so a person decides.
    """
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="ulid-harness-") as folder:
        workspace = Path(folder).resolve()
        copy, base_report = workspace / "base", workspace / "base.xml"
        try:
            commit = git("merge-base", base, "HEAD").strip()
            archive = subprocess.run(
                ["git", "archive", commit], cwd=ROOT, capture_output=True, check=True
            ).stdout
        except subprocess.CalledProcessError as error:
            return result("base tests", "failed", [str(error)], started)
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            members = [member for member in tar if not member.name.startswith("src/")]
            tar.extractall(copy, members=members, filter="data")
        copy_repository(copy, prefix="src/")
        python = make_environment(workspace / "env", copy)
        if not imports_copy(python, copy):
            return result("base tests", "failed", ["tests do not import the copied package"], started)
        command = [str(python), *PYTEST[1:], f"--junitxml={base_report}"]
        try:
            subprocess.run(
                command, cwd=copy, env=test_environment(), capture_output=True, timeout=STEP_TIMEOUT
            )
        except subprocess.TimeoutExpired:
            return result("base tests", "failed", [f"timed out after {STEP_TIMEOUT}s"], started)
        if not base_report.exists():
            return result("base tests", "failed", ["pytest wrote no report"], started)
        reasons = compare_with_base(*outcomes(base_report), outcomes(report)[0])
    return result("base tests", "review" if reasons else "passed", reasons, started)


# --- Mutation tests --------------------------------------------------------


def describe(tree, node):
    """Describe a mutated node without the text of error messages."""
    if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
        description = f"raise {ast.unparse(node.exc.func)}(...)"
        for parent in ast.walk(tree):
            if isinstance(parent, ast.If) and node in parent.body:
                description += f" when {ast.unparse(parent.test)}"
        return description
    return (ast.unparse(node).splitlines() or [""])[0]


def mutations(source, filename):
    """Return {identifier: mutated source}. Identifiers do not use line numbers."""
    count = len(list(ast.walk(ast.parse(source))))
    mutants, seen = {}, Counter()
    for index in range(count):
        for variant in range(2):
            tree = ast.parse(source)
            scopes = {}

            def visit(node, scope, scopes=scopes):
                for child in ast.iter_child_nodes(node):
                    named = isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                    scopes[child] = scope
                    visit(child, child.name if named else scope)

            visit(tree, "<module>")
            node = list(ast.walk(tree))[index]
            description = describe(tree, node)
            kind = mutate(tree, node, variant)
            if kind is None:
                break
            key = f"{filename}:{scopes[node]}: {description} [{kind}]"
            seen[key] += 1
            if seen[key] > 1:
                key += f" #{seen[key]}"
            mutants[key] = ast.unparse(ast.fix_missing_locations(tree))
    return mutants


def mutate(tree, node, variant):
    """Apply one mutation in place and return its name, or None if none applies."""
    if isinstance(node, (ast.If, ast.While, ast.IfExp)):
        node.test = ast.Constant(bool(variant))
        return ("never", "always")[variant]
    if variant:
        return None
    if isinstance(node, ast.Compare) and type(node.ops[0]) in INVERSE:
        node.ops[0] = INVERSE[type(node.ops[0])]()
        return "inverted"
    if isinstance(node, ast.BoolOp):
        node.op = ast.Or() if isinstance(node.op, ast.And) else ast.And()
        return "and/or swapped"
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        node.operand = ast.UnaryOp(ast.Not(), node.operand)
        return "inverted"
    if isinstance(node, ast.Raise):
        for parent in ast.walk(tree):
            for field in ("body", "orelse", "finalbody"):
                block = getattr(parent, field, None)
                if isinstance(block, list) and node in block:
                    block[block.index(node)] = ast.Pass()
        return "removed"
    if isinstance(node, ast.keyword) and node.arg in MUTATED_KEYWORDS:
        for parent in ast.walk(tree):
            if isinstance(parent, ast.Call) and node in parent.keywords:
                parent.keywords.remove(node)
        return "removed"
    return None


def tests_pass(python, copy, timeout):
    command = [str(python), *PYTEST[1:], "-x"]
    try:
        process = subprocess.run(
            command, cwd=copy, env=test_environment(), capture_output=True, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        return False
    return process.returncode == 0


def compare_survivors(survivors, mutants, known):
    """Return (new survivors, known entries that no longer apply)."""
    return sorted(set(survivors) - set(known)), sorted(
        key for key in known if key not in mutants or key not in survivors
    )


def check_mutations(jobs):
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="ulid-harness-") as folder:
        workspace = Path(folder).resolve()
        original = workspace / "original"
        copy_repository(original)
        python = make_environment(workspace / "original-env", original)

        # Without these controls, a broken copy or tests that import the
        # installed package instead of the copy would make the result meaningless.
        if not imports_copy(python, original):
            return result("mutation", "failed", ["tests do not import the copied package"], started)
        tests_started = time.monotonic()
        if not tests_pass(python, original, STEP_TIMEOUT):
            return result("mutation", "failed", ["tests fail in an unmodified copy"], started)
        timeout = max(MIN_MUTANT_TIMEOUT, 5 * (time.monotonic() - tests_started))

        def survives(job):
            number, path, source = job
            copy, environment = workspace / f"{number}", workspace / f"{number}-env"
            # Cached bytecode of the original could hide the mutation.
            shutil.copytree(original, copy, ignore=shutil.ignore_patterns("__pycache__"))
            try:
                (copy / path).write_text(source, encoding="utf-8")
                return tests_pass(make_environment(environment, copy), copy, timeout)
            finally:
                shutil.rmtree(copy)
                shutil.rmtree(environment, ignore_errors=True)

        if survives(("control", f"{PACKAGE}/__init__.py", "raise RuntimeError('control')\n")):
            return result("mutation", "failed", ["tests do not detect a broken package"], started)

        mutants = {}
        for file in sorted((original / PACKAGE).glob("*.py")):
            for key, source in mutations(file.read_text(encoding="utf-8-sig"), file.name).items():
                mutants[key] = (f"{PACKAGE}/{file.name}", source)
        work = [(number, *mutant) for number, mutant in enumerate(mutants.values())]
        with ThreadPoolExecutor(jobs) as pool:
            outcomes = list(pool.map(survives, work))

    survivors = [key for key, survived in zip(mutants, outcomes, strict=True) if survived]
    new, stale = compare_survivors(survivors, mutants, KNOWN_SURVIVORS)
    details = [f"{len(mutants)} mutants, {len(survivors)} undetected, {len(new)} new"]
    details += [f"undetected: {key}" for key in new]
    details += [f"listed in KNOWN_SURVIVORS but now detected or gone: {key}" for key in stale]
    # A listed mutant also disappears when the code it covers is deleted.
    status = "failed" if new else "review" if stale else "passed"
    return result("mutation", status, details, started)


# --- Verdict ---------------------------------------------------------------


def verdict(results):
    statuses = {item["status"] for item in results}
    if statuses & {"failed", "skipped"}:
        return "failed", 1
    return ("review", 2) if "review" in statuses else ("passed", 0)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--base", default="origin/main", help="branch the change will merge into")
    parser.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 2) // 2))
    args = parser.parse_args()
    sys.stdout.reconfigure(errors="backslashreplace")

    with tempfile.TemporaryDirectory(prefix="ulid-harness-") as folder:
        report = Path(folder) / "tests.xml"
        with ThreadPoolExecutor() as pool:
            futures = [
                pool.submit(run_command, "lint", [sys.executable, "-m", "ruff", "check", "."]),
                pool.submit(run_command, "types", [sys.executable, "-m", "mypy"]),
                pool.submit(run_command, "tests", [*PYTEST, f"--junitxml={report}"]),
                pool.submit(check_weakening, args.base),
            ]
            results = [future.result() for future in futures]
        if results[2]["status"] == "passed":
            results.append(check_base_tests(args.base, report))
            results.append(check_mutations(args.jobs))
        else:
            results.append(result("base tests", "skipped", ["tests must pass first"]))
            results.append(result("mutation", "skipped", ["tests must pass first"]))

    status, code = verdict(results)
    for item in results:
        print(f"{item['status']:<8}{item['name']} ({item['seconds']}s)")
        for line in item["details"]:
            print(f"        {line}")
    print(f"\n{status.upper()}")
    output = ROOT / "local-checks/harness.json"
    output.parent.mkdir(exist_ok=True)
    output.write_text(json.dumps({"status": status, "checks": results}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return code


if __name__ == "__main__":
    sys.exit(main())
