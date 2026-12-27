"""Run every local gate for a change and report one verdict.

    uv run --locked --extra orm python scripts/harness/check.py

Exit codes: 0 = passed, 1 = a check failed, 2 = passed, but a person must review
the change because it touches the checks themselves or weakens existing tests.

Results are also written to local-checks/harness.json. The script only reads the
repository; mutants run in a temporary copy.
"""

import argparse
import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = "src/django_ninja_ulid"
STEP_TIMEOUT = 300
MUTANT_TIMEOUT = 30
PYTEST = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]

# Mutants the test suite does not detect, with the reason each is tolerated.
# Remove an entry once a test detects it. Adding one needs human review.
KNOWN_SURVIVORS = {
    "orm.py:<module>: if error.name != 'ulid_django': [never]": "gap: no test imports orm with another module missing",
    "orm.py:<module>: raise [removed]": "gap: no test imports orm with another module missing",
    "orm.py:<module>: if error.name != 'ulid_django': [always]": "covered by scripts/check_type_install.py",
    "orm.py:<module>: error.name != 'ulid_django' [inverted]": "covered by scripts/check_type_install.py",
    "orm.py:<module>: raise ImportError('Django model integration requires python-ulid-django. Install django-ninja-ulid[orm] to use django_ninja_ulid.orm.') from error [removed]": "covered by scripts/check_type_install.py",
    "orm.py:related_ids: if isinstance(value, models.Manager): [never]": "gap: Ninja converts managers to lists first; direct use is untested",
    "orm.py:related_ids: if isinstance(value, models.QuerySet): [never]": "gap: Ninja converts querysets to lists first; direct use is untested",
    "orm.py:_ulid_target: if isinstance(target, models.CompositePrimaryKey): [never]": "gap: relation to a composite key is untested; Django's checks also reject it",
    "orm.py:_ulid_target: raise ValueError(f'{field.name}: composite primary keys are not supported') [removed]": "gap: relation to a composite key is untested; Django's checks also reject it",
    "orm.py:create_ulid_response_schema: str(field.help_text) if field.help_text else None [always]": "gap: an empty help_text is untested",
    "orm.py:create_ulid_response_schema: field.attname if field.is_relation else None [always]": "equivalent: attname is the field name for non-relations",
    "_types.py:<module>: when_used='always' [removed]": "equivalent: 'always' is Pydantic's default",
}

PROTECTED = re.compile(
    r"\.github/workflows/|scripts/harness/|scripts/(check_\w+|ci_matrix|run_matrix)\.py$"
    r"|ci-matrix\.json$|tests/conftest\.py$|(.*/)?(\.?ruff\.toml|\.?mypy\.ini|\.?pytest\.(ini|toml)|setup\.cfg|tox\.ini)$"
)
SUPPRESSION = re.compile(
    r"#\s*(type:\s*ignore|noqa|ruff:\s*noqa|mypy:|pragma:\s*no cover)"
    r"|pytest\.(mark\.(skip|skipif|xfail)|skip|xfail|importorskip)\b"
)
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
            command, cwd=ROOT, text=True, capture_output=True, timeout=STEP_TIMEOUT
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
        ["git", *args], cwd=ROOT, text=True, capture_output=True, check=True
    ).stdout


def test_strength(source):
    """Map each test name to its number of assertions, including pytest.raises."""
    tests = {}
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            tests[node.name] = sum(
                isinstance(child, ast.Assert)
                or (isinstance(child, ast.Attribute) and child.attr == "raises")
                for child in ast.walk(node)
            )
    return tests


def weakened_tests(before, after):
    old, new = test_strength(before), test_strength(after)
    for name, count in old.items():
        if name not in new:
            yield f"test removed or renamed: {name}"
        elif new[name] < count:
            yield f"fewer assertions in {name}: {count} -> {new[name]}"


def suppressions(before, after):
    added = Counter(after.splitlines()) - Counter(before.splitlines())
    return [f"check suppressed: {line.strip()}" for line in added if SUPPRESSION.search(line)]


def tool_settings(source):
    tools = tomllib.loads(source).get("tool", {}) if source else {}
    return {name: tools.get(name) for name in ("ruff", "mypy", "pytest")}


def check_weakening(base):
    started = time.monotonic()
    try:
        commit = git("merge-base", base, "HEAD").strip()
        changed = git("diff", "--name-only", "--no-renames", "-z", commit).split("\0")
        changed += git("ls-files", "--others", "--exclude-standard", "-z").split("\0")
        existing = set(git("ls-tree", "-r", "--name-only", "-z", commit).split("\0"))
        findings = []
        for path in sorted(set(filter(None, changed))):
            if PROTECTED.match(path):
                findings.append(f"{path}: changes the checks themselves")
            if not path.endswith((".py", ".toml")):
                continue
            before = git("show", f"{commit}:{path}") if path in existing else ""
            file = ROOT / path
            after = file.read_text() if file.exists() else ""
            messages = []
            if path == "pyproject.toml" and tool_settings(before) != tool_settings(after):
                messages.append("ruff, mypy, or pytest settings changed")
            if path.endswith(".py") and not path.startswith("scripts/harness/"):
                messages += suppressions(before, after)
                if path.startswith("tests/"):
                    messages += weakened_tests(before, after)
            findings += [f"{path}: {message}" for message in messages]
    except (subprocess.CalledProcessError, SyntaxError, tomllib.TOMLDecodeError) as error:
        message = getattr(error, "stderr", None) or str(error)
        return result("weakening", "failed", [message.strip()], started)
    return result("weakening", "review" if findings else "passed", findings, started)


# --- Mutation tests --------------------------------------------------------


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
            description = (ast.unparse(node).splitlines() or [""])[0]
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


def copy_repository(destination):
    for name in git("ls-files", "--cached", "--others", "--exclude-standard", "-z").split("\0"):
        if name and (ROOT / name).is_file():
            target = destination / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, target)


def tests_pass(copy):
    environment = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(copy / "src"), str(copy / "tests")]),
        "PYTHONDONTWRITEBYTECODE": "1",
        # Mutants share one machine, so never point them at one shared server.
        "ULID_TEST_DATABASE": "sqlite",
    }
    try:
        process = subprocess.run(
            [*PYTEST, "-x"], cwd=copy, env=environment, capture_output=True, timeout=MUTANT_TIMEOUT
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
        workspace = Path(folder)
        original = workspace / "original"
        copy_repository(original)

        def survives(job):
            number, path, source = job
            copy = workspace / str(number)
            shutil.copytree(original, copy)
            try:
                (copy / path).write_text(source)
                return tests_pass(copy)
            finally:
                shutil.rmtree(copy)

        # Without these controls, a broken copy or tests that import the
        # installed package instead of the copy would make the result meaningless.
        entry = f"{PACKAGE}/__init__.py"
        if not tests_pass(original):
            return result("mutation", "failed", ["tests fail in an unmodified copy"], started)
        if survives(("control", entry, "raise RuntimeError('control')\n")):
            return result("mutation", "failed", ["tests do not import the copied package"], started)

        mutants = {}
        for file in sorted((original / PACKAGE).glob("*.py")):
            for key, source in mutations(file.read_text(), file.name).items():
                mutants[key] = (f"{PACKAGE}/{file.name}", source)
        work = [(number, *mutant) for number, mutant in enumerate(mutants.values())]
        with ThreadPoolExecutor(jobs) as pool:
            outcomes = list(pool.map(survives, work))

    survivors = [key for key, survived in zip(mutants, outcomes, strict=True) if survived]
    new, stale = compare_survivors(survivors, mutants, KNOWN_SURVIVORS)
    details = [f"{len(mutants)} mutants, {len(survivors)} undetected, {len(new)} new"]
    details += [f"undetected: {key}" for key in new]
    details += [f"remove from KNOWN_SURVIVORS: {key}" for key in stale]
    return result("mutation", "failed" if new else "passed", details, started)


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

    with ThreadPoolExecutor() as pool:
        futures = [
            pool.submit(run_command, "lint", [sys.executable, "-m", "ruff", "check", "."]),
            pool.submit(run_command, "types", [sys.executable, "-m", "mypy"]),
            pool.submit(run_command, "tests", PYTEST),
            pool.submit(check_weakening, args.base),
        ]
        results = [future.result() for future in futures]
    if results[2]["status"] == "passed":
        results.append(check_mutations(args.jobs))
    else:
        results.append(result("mutation", "skipped", ["tests must pass first"]))

    status, code = verdict(results)
    for item in results:
        print(f"{item['status']:<8}{item['name']} ({item['seconds']}s)")
        for line in item["details"]:
            print(f"        {line}")
    print(f"\n{status.upper()}")
    output = ROOT / "local-checks/harness.json"
    output.parent.mkdir(exist_ok=True)
    output.write_text(json.dumps({"status": status, "checks": results}, indent=2, ensure_ascii=False) + "\n")
    return code


if __name__ == "__main__":
    sys.exit(main())
