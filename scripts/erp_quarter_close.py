"""Check the quarter-close fixture dates before starting its PostgreSQL runner."""
import argparse
import ast
import hashlib
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path

TEST_FILE = Path("tests/accounting/test_quarter_closing_commands.py")
TEST_NAME = "test_pg_bdr_quarter_matches_months_and_freezes_approved_version"
PARAMETER = "opening_date"
CASE_IDS = {"on-start", "inside-quarter"}


@dataclass(frozen=True)
class Posting:
    line: int
    day: date
    opening: bool = False


class DateConflict(ValueError):
    pass


def named(node, name):
    return isinstance(node, ast.Name) and node.id == name


def service_post(node):
    return isinstance(node, ast.Attribute) and named(node.value, "service") and node.attr == "post"


def mentions_posting(statement):
    return any(isinstance(node, ast.Call) and (service_post(node.func) or named(node.func, "posting")
               or named(node.func, "record_income")) for node in ast.walk(statement))


def unsupported(node):
    return ValueError(f"line {node.lineno}: unsupported quarter posting fixture")


def awaited_call(statement):
    if isinstance(statement, (ast.Assign, ast.Expr)) and isinstance(statement.value, ast.Await):
        call = statement.value.value
        if isinstance(call, ast.Call):
            return call
    raise unsupported(statement)


def posting_keywords(call):
    if not isinstance(call, ast.Call) or not named(call.func, "posting") or any(
        item.arg is None for item in call.keywords
    ):
        raise unsupported(call)
    return {item.arg: item.value for item in call.keywords}


def check_income_helper(function):
    # In this fixture the helper creates one ordinary posting using the supplied day.
    if len(function.body) != 3 or len(function.args.args) != 7 or function.args.args[4].arg != "day":
        raise unsupported(function)
    setup, save, _commit = function.body
    if not (isinstance(setup, ast.Assign) and len(setup.targets) == 1 and named(setup.targets[0], "data")):
        raise unsupported(setup)
    keywords = posting_keywords(setup.value)
    post = awaited_call(save)
    if not (named(keywords.get("posting_date"), "day") and "opening" not in keywords
            and service_post(post.func) and len(post.args) == 4 and named(post.args[2], "data")):
        raise unsupported(function)


def posting_rows(statements, variables):
    for statement in statements:
        if not mentions_posting(statement):
            continue
        if isinstance(statement, ast.AsyncWith) and not any(mentions_posting(item) for item in statement.items):
            yield from posting_rows(statement.body, variables)
            continue
        if isinstance(statement, ast.For) and not statement.orelse and len(statement.body) == 1:
            names = statement.target.elts if isinstance(statement.target, ast.Tuple) else [statement.target]
            if not all(isinstance(name, ast.Name) for name in names):
                raise unsupported(statement)
            values = ast.literal_eval(statement.iter)
            if not isinstance(values, (tuple, list)) or not values:
                raise unsupported(statement)
            for value in values:
                row = value if isinstance(statement.target, ast.Tuple) else [value]
                yield from posting_rows(statement.body, {**variables, **dict(zip(
                    (name.id for name in names), row, strict=True))})
            continue
        call = awaited_call(statement)
        if named(call.func, "record_income") and len(call.args) == 7 and not call.keywords:
            value, opening = call.args[4], False
        elif service_post(call.func) and len(call.args) == 4 and not call.keywords:
            keywords = posting_keywords(call.args[2])
            value = keywords["posting_date"]
            opening = ast.literal_eval(keywords.get("opening", ast.Constant(False)))
            if type(opening) is not bool or (opening and "correction_of" in keywords):
                raise unsupported(call)
        else:
            raise unsupported(statement)
        raw = variables[value.id] if isinstance(value, ast.Name) else ast.literal_eval(value)
        try:
            day = date.fromisoformat(raw)
        except (ValueError, TypeError) as error:
            raise DateConflict(f"line {call.lineno}: invalid posting date {raw!r}") from error
        if day.isoformat() != raw:
            raise DateConflict(f"line {call.lineno}: posting date must use YYYY-MM-DD")
        yield Posting(call.lineno, day, opening)


def case_bindings(test):
    if not test.decorator_list:
        return [(None, {})]
    if len(test.decorator_list) != 1:
        raise unsupported(test)
    marker = test.decorator_list[0]
    if not (isinstance(marker, ast.Call) and ast.unparse(marker.func) == "pytest.mark.parametrize"
            and len(marker.args) == 2 and isinstance(marker.args[0], ast.Constant)
            and marker.args[0].value == PARAMETER and len(marker.keywords) == 1
            and marker.keywords[0].arg == "ids"
            and any(arg.arg == PARAMETER for arg in test.args.args)):
        raise unsupported(marker)
    dates = ast.literal_eval(marker.args[1])
    ids = ast.literal_eval(marker.keywords[0].value)
    if not (isinstance(dates, (tuple, list)) and isinstance(ids, (tuple, list))
            and len(dates) == len(ids) == len(CASE_IDS) and set(ids) == CASE_IDS):
        raise unsupported(marker)
    for node in ast.walk(test):
        if named(node, PARAMETER) and isinstance(node.ctx, (ast.Store, ast.Del)):
            raise unsupported(node)
    return [(case, {PARAMETER: value}) for case, value in zip(ids, dates, strict=True)]


def fixture_cases(content):
    module = ast.parse(content)
    tests = [node for node in module.body if isinstance(node, ast.AsyncFunctionDef) and node.name == TEST_NAME]
    helpers = [node for node in module.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "record_income"]
    if len(tests) != 1 or len(helpers) != 1:
        raise ValueError("quarter test or income helper not found uniquely")
    check_income_helper(helpers[0])
    cases = {}
    for case, variables in case_bindings(tests[0]):
        try:
            rows = list(posting_rows(tests[0].body, variables))
            if not any(row.opening for row in rows) or all(row.opening for row in rows):
                raise ValueError("expected opening balances and ordinary test postings")
            validate(rows)
        except DateConflict as error:
            if case is None:
                raise
            raise DateConflict(f"{case}: {error}") from error
        cases[case] = rows
    return cases


def validate(rows):
    cutover = None
    ordinary = False
    for row in rows:
        if row.opening:
            if ordinary or row.day.day != 1:
                raise DateConflict(f"line {row.line}: opening balances must precede operations "
                                   f"and use the first of a month ({row.day})")
            if cutover is not None and row.day != cutover:
                raise DateConflict(f"line {row.line}: opening date {row.day} differs from {cutover}")
            cutover = row.day
        else:
            ordinary = True
            if cutover is not None and row.day < cutover:
                raise DateConflict(f"line {row.line}: posting {row.day} predates opening balances {cutover}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--erp-root", type=Path, required=True)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    start = time.perf_counter()
    try:
        content = (args.erp_root / TEST_FILE).read_bytes()
        cases = fixture_cases(content)
    except DateConflict as error:
        print(f"PREFLIGHT REJECT {error}; elapsed_ms={(time.perf_counter() - start) * 1000:.2f}", flush=True)
        return 1
    except (OSError, ValueError, SyntaxError, KeyError, TypeError) as error:
        print(f"PREFLIGHT HOLD {error}", flush=True)
        return 2
    variants = f" cases={','.join(cases)}" if None not in cases else ""
    postings = sum(map(len, cases.values()))
    print(f"PREFLIGHT PASS postings={postings}{variants} fixture_sha256={hashlib.sha256(content).hexdigest()} "
          f"elapsed_ms={(time.perf_counter() - start) * 1000:.2f}", flush=True)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    return subprocess.run(command, cwd=args.erp_root).returncode if command else 0


if __name__ == "__main__":
    sys.exit(main())
