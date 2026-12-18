"""Propose a fix for one finding, and check it under the same schedules.

Each fix is a fixed template, not generated text: it changes the handler in one
known way. The fix goes to a copy of the project, and every schedule of the
handler runs again there; the user's own files stay as they are.
"""

import ast
import difflib
import json
import shutil
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from twice.classifier import Finding
from twice.config import load_config

SKIPPED_FOLDERS = {".git", ".venv", "__pycache__", "node_modules"}
SIMPLE_STATEMENTS = (ast.Expr, ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Return)
FAILURES = "failures"


class FixError(Exception):
    """No fix can be proposed or checked; the text says why."""


@dataclass(frozen=True)
class FixResult:
    handler: str
    tw_id: str
    before: int
    after: int
    fixed_file: Path
    diff_file: Path


@dataclass(frozen=True)
class _Write:
    """A DynamoDB write that no condition guards."""

    call: ast.Call
    statement: ast.stmt
    in_transaction: bool
    put_index: int
    key_name: str
    # The condition goes right before this node: the key "Item" or the keyword Item=.
    before: ast.AST
    is_keyword: bool
    # The line of the "{" or "(" that holds `before`.
    opening_line: int


def apply_fix(finding: Finding, source: str) -> str | None:
    """Return the fixed source, or None when no template fits this finding."""
    templates = {"TW03": _conditional_put, "TW07b": _report_failures}
    template = templates.get(finding.tw_id or "")
    return template(source, finding.line) if template else None


def verify_fix(
    finding_id: str,
    config_path: Path,
    report_dir: Path,
    scan: Callable[[Path, Path, list[str]], int],
) -> FixResult:
    """Fix a copy of the project, scan the copy, and save the fix next to the report.

    `scan` runs one scan, as `twice scan` does, and returns its exit code.
    """
    findings = _read_findings(report_dir)
    finding = next((f for f in findings if f.id == finding_id), None)
    if finding is None:
        raise FixError(f"{report_dir / 'findings.json'} has no finding {finding_id}")
    handler = load_config(config_path).handlers[finding.handler]
    project = config_path.resolve().parent
    # The write can stand in a module that the handler imports.
    code_file = (handler.project_root / finding.file).resolve()
    if not code_file.is_relative_to(project) or not code_file.is_file():
        raise FixError(f"{finding.file} is not a file in the folder of the config file")
    source = code_file.read_text(encoding="utf-8")
    fixed = apply_fix(finding, source)
    if fixed is None:
        raise FixError(
            f"no fix template fits {finding_id} ({finding.tw_id or 'not classified'}); "
            "templates exist for TW03 and TW07b"
        )
    relative = code_file.relative_to(project)
    with tempfile.TemporaryDirectory(prefix="twice-fix-") as work:
        copy = Path(work) / "project"
        shutil.copytree(project, copy, ignore=_skip(report_dir.resolve()))
        (copy / relative).write_text(fixed, encoding="utf-8")
        copy_report = Path(work) / "report"
        code = scan(copy / config_path.name, copy_report, [finding.handler])
        if code not in (0, 1):
            raise FixError("the fixed handler could not be judged")
        after = _read_findings(copy_report)
    fixes = report_dir / "fixes"
    fixes.mkdir(parents=True, exist_ok=True)
    fixed_file = fixes / f"{finding.handler}.py"
    fixed_file.write_text(fixed, encoding="utf-8")
    diff_file = fixes / f"{finding.handler}.diff"
    name = relative.as_posix()
    diff = difflib.unified_diff(
        source.splitlines(keepends=True),
        fixed.splitlines(keepends=True),
        fromfile=f"a/{name}",
        tofile=f"b/{name}",
    )
    diff_file.write_text("".join(diff), encoding="utf-8")
    return FixResult(
        handler=finding.handler,
        tw_id=finding.tw_id or "",
        before=sum(f.handler == finding.handler for f in findings),
        after=sum(f.handler == finding.handler for f in after),
        fixed_file=fixed_file,
        diff_file=diff_file,
    )


def _read_findings(report_dir: Path) -> list[Finding]:
    path = report_dir / "findings.json"
    if not path.is_file():
        raise FixError(f"{report_dir} holds no scan; run `twice scan` first")
    return [
        Finding(**{name: value for name, value in entry.items() if name != "context"})
        for entry in json.loads(path.read_text(encoding="utf-8"))
    ]


def _skip(report_dir: Path) -> Callable[[str, list[str]], set[str]]:
    def skipped(folder: str, names: list[str]) -> set[str]:
        return {
            name
            for name in names
            if name in SKIPPED_FOLDERS or (Path(folder) / name).resolve() == report_dir
        }

    return skipped


def _conditional_put(source: str, line: int) -> str | None:
    """TW03: write the marker only if it is not there yet, and skip a done request.

    A read before the write cannot stop two deliveries that read at the same time;
    a condition in the write itself can.
    """
    writes = list(_unguarded_writes(ast.parse(source)))
    if not writes:
        return None
    write = next((w for w in writes if _covers(w.statement, line)), writes[0])
    condition = f"attribute_not_exists({write.key_name})"
    column = write.before.col_offset
    if write.is_keyword:
        text = f'ConditionExpression="{condition}",'
    else:
        text = f'"ConditionExpression": "{condition}",'
    on_own_line = write.before.lineno != write.opening_line
    text += "\n" + " " * column if on_own_line else " "
    first, last = write.statement.lineno, write.statement.end_lineno
    # The new line moves the statement down, or makes it longer when it is inside.
    if on_own_line:
        first += write.before.lineno < first
        last += write.before.lineno <= last
    handler = _except_lines(source, write)
    source = _insert(source, write.before.lineno, column, text)
    return _wrap_in_try(source, first, last, write.statement.col_offset, handler)


def _covers(statement: ast.stmt, line: int) -> bool:
    return statement.lineno <= line <= statement.end_lineno


def _unguarded_writes(tree: ast.Module) -> Iterator[_Write]:
    assignments = {
        node.targets[0].id: node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and isinstance(node.value, ast.Dict)
    }
    for statement in _simple_statements(tree):
        for node in ast.walk(statement):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            arguments = {kw.arg: kw for kw in node.keywords}
            if node.func.attr == "put_item" and "ConditionExpression" not in arguments:
                item = arguments.get("Item")
                key = _first_key(item.value) if item else None
                if key:
                    yield _Write(node, statement, False, 0, key, item, True, node.lineno)
            if node.func.attr == "transact_write_items" and "TransactItems" in arguments:
                write = _unguarded_put(node, statement, arguments, assignments)
                if write:
                    yield write


def _unguarded_put(call, statement, arguments, assignments) -> _Write | None:
    items = arguments["TransactItems"].value
    if not isinstance(items, ast.List):
        return None
    for index, element in enumerate(items.elts):
        put = _value_of(element, "Put")
        if isinstance(put, ast.Name):
            put = assignments.get(put.id)
        if not isinstance(put, ast.Dict) or _value_of(put, "ConditionExpression"):
            continue
        item_key = next(
            (k for k in put.keys if isinstance(k, ast.Constant) and k.value == "Item"),
            None,
        )
        key = _first_key(_value_of(put, "Item"))
        if item_key is not None and key:
            return _Write(
                call, statement, True, index, key, item_key, False, put.lineno
            )
    return None


def _value_of(node: ast.AST | None, name: str) -> ast.AST | None:
    if not isinstance(node, ast.Dict):
        return None
    for key, value in zip(node.keys, node.values, strict=True):
        if isinstance(key, ast.Constant) and key.value == name:
            return value
    return None


def _first_key(node: ast.AST | None) -> str | None:
    """The first attribute of an item, which Twice takes for the request's key."""
    if isinstance(node, ast.Dict) and node.keys:
        first = node.keys[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            return first.value
    return None


def _simple_statements(tree: ast.Module):
    for node in ast.walk(tree):
        for field in ("body", "orelse", "finalbody"):
            for statement in getattr(node, field, []):
                if isinstance(statement, SIMPLE_STATEMENTS):
                    yield statement


def _except_lines(source: str, write: _Write) -> list[str]:
    client = ast.get_source_segment(source, write.call.func.value)
    if write.in_transaction:
        return [
            f"except {client}.exceptions.TransactionCanceledException as error:\n",
            "    # The marker exists, so another delivery has done this request.\n",
            f'    reason = error.response["CancellationReasons"][{write.put_index}]["Code"]\n',
            '    if reason != "ConditionalCheckFailed":\n',
            "        raise\n",
        ]
    if not _has_typed_values(write.before.value):
        # A Table of boto3.resource takes plain values, and has no exceptions itself.
        client = f"{client}.meta.client"
    return [
        f"except {client}.exceptions.ConditionalCheckFailedException:\n",
        "    # The marker exists, so another delivery has done this request.\n",
        "    pass\n",
    ]


def _has_typed_values(item: ast.Dict) -> bool:
    """Say whether an item is written as a client needs it, as in {"S": "r-1"}."""
    first = item.values[0]
    return isinstance(first, ast.Dict) and _first_key(first) in ("S", "N", "B")


def _wrap_in_try(
    source: str, first: int, last: int, column: int, handler: list[str]
) -> str:
    lines = source.splitlines(keepends=True)
    indent = " " * column
    body = ["    " + line if line.strip() else line for line in lines[first - 1 : last]]
    wrapped = [f"{indent}try:\n", *body, *(indent + line for line in handler)]
    return "".join(lines[: first - 1] + wrapped + lines[last:])


def _report_failures(source: str, _line: int) -> str | None:
    """TW07b: report the record whose processing failed, instead of hiding it.

    With ReportBatchItemFailures on, a record that is not reported counts as done,
    and Lambda deletes its message.
    """
    tree = ast.parse(source)
    for function in ast.walk(tree):
        if not isinstance(function, ast.FunctionDef):
            continue
        if any(isinstance(n, ast.Name) and n.id == FAILURES for n in ast.walk(function)):
            continue
        loop = next(
            (
                node
                for node in function.body
                if isinstance(node, ast.For) and isinstance(node.target, ast.Name)
            ),
            None,
        )
        if loop is None:
            continue
        guarded = next((n for n in loop.body if isinstance(n, ast.Try)), None)
        if guarded is None or not guarded.handlers:
            continue
        return _add_failure_report(source, function, loop, guarded.handlers[0])
    return None


def _add_failure_report(source, function, loop, handler) -> str:
    """Each edit replaces lines[start:end]; an edit with start == end inserts."""
    lines = source.splitlines(keepends=True)
    last = handler.body[-1]
    leaves = isinstance(last, ast.Continue | ast.Pass)
    report_at = last.lineno - 1 if leaves else last.end_lineno
    report = f'failures.append({{"itemIdentifier": {loop.target.id}["messageId"]}})'
    returned = 'return {"batchItemFailures": failures}\n'
    edits = [
        (loop.lineno - 1, loop.lineno - 1, 0, " " * loop.col_offset + "failures = []\n"),
        (report_at, report_at, 1, " " * last.col_offset + report + "\n"),
    ]
    later = [
        node
        for node in ast.walk(function)
        if isinstance(node, ast.Return) and node.lineno > loop.end_lineno
    ]
    if later:
        old = later[0]
        edits.append((old.lineno - 1, old.end_lineno, 2, " " * old.col_offset + returned))
    else:
        edits.append((loop.end_lineno, loop.end_lineno, 2, " " * loop.col_offset + returned))
    # From the bottom up, so that the lines of the edits still to come stay where
    # they were. At one line, the later text goes in first and ends up below.
    for start, end, _, text in sorted(edits, key=lambda e: (e[0], e[2]), reverse=True):
        lines[start:end] = [text]
    return "".join(lines)


def _insert(source: str, lineno: int, column: int, text: str) -> str:
    lines = source.splitlines(keepends=True)
    line = lines[lineno - 1].encode("utf-8")
    # ast counts columns in bytes of UTF-8.
    lines[lineno - 1] = (line[:column] + text.encode("utf-8") + line[column:]).decode(
        "utf-8"
    )
    return "".join(lines)
