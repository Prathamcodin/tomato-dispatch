"""Bugs on purpose: are the tests any good? A test that would also pass with a bug in the code says nothing.

This makes small bugs in one file, one at a time, in a copy of the project: "<" becomes "<=", "and" becomes "or", a condition
is always true or never, a statement is left out, a number is one more. For each one it runs the given tests. If they still
pass, nobody would have noticed that bug: it is printed, with its line.

  python scripts/bugs.py app/riders/offers.py tests/test_dispatch.py tests/test_hardening.py [--share 0.2]

Some bugs make no difference to anybody (a pause of 16 s instead of 15), so nobody has to notice every one of them. The tests need
Postgres and Redis (docker compose up -d postgres redis), and a database of their own: tomato_bugs."""

import argparse
import ast
import os
import random
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COMPARE = {ast.Lt: ("<", "<="), ast.LtE: ("<=", "<"), ast.Gt: (">", ">="), ast.GtE: (">=", ">"), ast.Eq: ("==", "!="), ast.NotEq: ("!=", "=="),
           ast.Is: ("is", "is not"), ast.IsNot: ("is not", "is"), ast.In: ("in", "not in"), ast.NotIn: ("not in", "in")}  # fmt: skip
ARITHMETIC = {ast.Add: ("+", "-"), ast.Sub: ("-", "+"), ast.Mult: ("*", "/"), ast.Div: ("/", "*")}
NO_PROMISES = ("log.", "Field", "Query", "Header", "APIRouter", "mapped_column", "Index", "CheckConstraint")  # descriptions, log lines


@dataclass(frozen=True)
class Bug:
    line: int
    start: int  # bytes
    end: int
    was: str
    now: str


def bugs_in(source: str) -> Iterator[Bug]:
    """Every small bug there can be in this file."""
    raw, tree = source.encode(), ast.parse(source)
    begins = [0]
    for line in source.splitlines(keepends=True):
        begins.append(begins[-1] + len(line.encode()))
    parent = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}

    def place(node: ast.expr | ast.stmt) -> tuple[int, int]:
        return begins[node.lineno - 1] + node.col_offset, begins[node.end_lineno - 1] + node.end_col_offset

    def counts(node: ast.AST) -> bool:
        """Inside a function, and not in a log line, an annotation or a description."""
        inside = False
        while node in parent:
            above = parent[node]
            if isinstance(node, ast.Call) and ast.unparse(node.func).startswith(NO_PROMISES):
                return False
            if isinstance(above, (ast.FunctionDef, ast.AsyncFunctionDef)):
                inside = True
                if node in above.decorator_list or node is above.returns:
                    return False
            if isinstance(above, (ast.arg, ast.AnnAssign)) and node is above.annotation:
                return False
            node = above
        return inside

    def bug(node: ast.expr | ast.stmt, start: int, end: int, now: str) -> Iterator[Bug]:
        was = raw[start:end].decode()
        if was != now and counts(node):
            yield Bug(node.lineno, start, end, was, now)

    def between(node: ast.expr, left: ast.expr, right: ast.expr, sign: str, other: str) -> Iterator[Bug]:
        start, end = place(left)[1], place(right)[0]
        gap = raw[start:end].decode()
        if sign in gap:
            yield from bug(node, start, end, gap.replace(sign, other, 1))

    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            for left, operator, right in zip([node.left, *node.comparators], node.ops, node.comparators, strict=False):
                yield from between(node, left, right, *COMPARE[type(operator)])
        elif isinstance(node, ast.BoolOp):
            words = ("and", "or") if isinstance(node.op, ast.And) else ("or", "and")
            for left, right in zip(node.values, node.values[1:], strict=False):
                yield from between(node, left, right, *words)
        elif isinstance(node, ast.BinOp) and type(node.op) in ARITHMETIC and not isinstance(node.left, ast.JoinedStr):
            yield from between(node, node.left, node.right, *ARITHMETIC[type(node.op)])
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            yield from bug(node, *place(node), f"({ast.unparse(node.operand)})")
        elif isinstance(node, ast.Constant) and not isinstance(parent.get(node), (ast.JoinedStr, ast.FormattedValue, ast.Expr)):
            if isinstance(node.value, bool):
                yield from bug(node, *place(node), str(not node.value))
            elif isinstance(node.value, (int, float)):
                yield from bug(node, *place(node), repr(node.value + 1))
        elif isinstance(node, (ast.If, ast.IfExp)):
            for always in ("True", "False"):
                yield from bug(node.test, *place(node.test), always)
        elif isinstance(node, ast.Expr) and not isinstance(node.value, (ast.Constant, ast.Yield)):
            yield from bug(node.value, *place(node), "pass")
        elif isinstance(node, ast.Return) and node.value is not None and not isinstance(node.value, ast.Constant):
            yield from bug(node, *place(node.value), "None")


def noticed(project: Path, tests: list[str]) -> bool:
    env = os.environ | {"TEST_DATABASE_URL": "postgresql+asyncpg://tomato:tomato@localhost:5433/tomato_bugs", "TEST_REDIS_URL": "redis://localhost:6380/14"}
    command = [sys.executable, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider", *tests]
    try:
        return subprocess.run(command, cwd=project, env=env, capture_output=True, timeout=300).returncode != 0
    except subprocess.TimeoutExpired:  # it stands still: that is noticed too
        return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("file", help="the file that gets the bugs")
    parser.add_argument("tests", nargs="+", help="the tests that should notice")
    parser.add_argument("--share", type=float, default=1.0, help="only so many of the bugs, chosen at random")
    options = parser.parse_args()
    source = (ROOT / options.file).read_text(encoding="utf-8")
    bugs = [bug for bug in dict.fromkeys(bugs_in(source)) if random.Random(f"{bug}").random() < options.share]
    with tempfile.TemporaryDirectory(prefix="tomato-bugs-") as folder:
        project = Path(folder) / "project"
        shutil.copytree(ROOT, project, ignore=shutil.ignore_patterns(".git", ".venv", "__pycache__", "reports", ".env", "*_cache"))
        if noticed(project, options.tests):
            print("The tests fail even without a bug. Nothing can be said like that.")
            return 2
        missed = []
        for number, bug in enumerate(bugs, 1):
            broken = source.encode()[: bug.start] + bug.now.encode() + source.encode()[bug.end :]
            (project / options.file).write_bytes(broken)
            shutil.rmtree((project / options.file).parent / "__pycache__", ignore_errors=True)  # Python only looks at the second and the size
            if not noticed(project, options.tests):
                missed.append(bug)
                print(f"{options.file}:{bug.line}: nobody noticed that {' '.join(bug.was.split())[:80]!r} had become {bug.now[:80]!r}", flush=True)
            print(f"{number} of {len(bugs)}, {number - len(missed)} noticed", end="\r", file=sys.stderr)
    print(f"{len(bugs) - len(missed)} of {len(bugs)} bugs were noticed ({(len(bugs) - len(missed)) / max(1, len(bugs)):.0%})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
