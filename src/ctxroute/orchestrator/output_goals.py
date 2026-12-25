"""Check explicit public complaints against proposed postconditions, without running code."""

import ast
import re
from collections.abc import Iterator

# A single example assignment is ambiguous. Require a complaint in the prose
# before interpreting copies in the transcript as behavior to remove.
_REDUNDANT = re.compile(
    r"\b(?:(?:just|mere|merely|redundant|unnecessary|extra|avoid|without|remove)"
    r"\s+(?:(?:an?|the|whole|matrix|input|full|of)\s+)*cop(?:y|ies|ying)|"
    r"cop(?:y|ies|ying)\s+(?:is|are)\s+(?:unnecessary|redundant))\b"
    r"|(?:多余|冗余|不必要|避免|消除|只是).{0,10}(?:复制|拷贝|副本)",
    re.I,
)
_COPY = re.compile(
    r"\b(?:cop(?:y|ies|ied|ying)|aliases|duplicate\w*|temporar\w*)\b|复制|副本|拷贝|临时", re.I
)
_LAYOUT = re.compile(
    r"\b(?:flatten\w*|flat|[12]-?d|two[- ]dimensional|indexing|subscripts?)\b|\]\s*\[|二维|下标",
    re.I,
)
_ASSIGN = re.compile(
    r"\b([A-Za-z_]\w*)\s*((?:\[\s*\d+\s*\]\s*)+)=\s*"
    r"([A-Za-z_]\w*)\s*((?:\[\s*\d+\s*\]\s*)+)(?=;|$)",
    re.M,
)


def copy_complaint(task: str) -> str:
    """Only ground a copy rule in the observed section of an explicit complaint."""
    prose = re.sub(r"```.*?```", "", task, flags=re.S)
    if not _REDUNDANT.search(prose):
        return ""
    return re.split(r"(?im)^\s*(?:expected|desired|期望|预期)\s*(?:output|result|输出|结果)", task)[
        0
    ]


def indexed_copies(text: str) -> Iterator[tuple[str, str, tuple[int, ...]]]:
    for dest, i, src, j in _ASSIGN.findall(text):
        if dest != src and "".join(i.split()) == "".join(j.split()):
            digits = re.findall(r"\d+", i)
            if all(len(n) <= 12 for n in digits):
                yield dest, src, tuple(map(int, digits))


def _copies(text: str) -> set[tuple[str, str]]:
    return {(dest, src) for dest, src, _ in indexed_copies(text)}


def _required_literals(
    expr: ast.expr,
    names: dict[str, str],
    helpers: dict[str, ast.FunctionDef],
    observed: str = "actual",
) -> Iterator[tuple[str, str]]:
    """Follow required comparisons and one direct guard helper, preserving negative controls."""
    if isinstance(expr, ast.BoolOp) and isinstance(expr.op, ast.And):
        for item in expr.values:
            yield from _required_literals(item, names, helpers, observed)
        return
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name):
        helper = helpers.get(expr.func.id)
        if helper:
            for param, arg in zip(helper.args.args, expr.args, strict=False):
                if isinstance(arg, ast.Name) and arg.id == observed:
                    for stmt in helper.body:
                        if isinstance(stmt, ast.Return) and stmt.value:
                            for _, text in _required_literals(stmt.value, names, {}, param.arg):
                                yield "setup", text
        return
    if not isinstance(expr, ast.Compare) or len(expr.ops) != 1:
        return
    if not isinstance(expr.ops[0], (ast.In, ast.Eq)):
        return
    if not any(isinstance(n, ast.Name) and n.id == observed for n in ast.walk(expr)):
        return
    for node in (expr.left, expr.comparators[0]):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield "expect", node.value
        elif isinstance(node, ast.Name) and node.id in names:
            yield "expect", names[node.id]


def check_copy_goal(
    task: str,
    values: dict[str, str],
    setup: ast.Module,
    predicate: ast.expr | None,
    issues: dict[str, str],
) -> set[str]:
    observed = copy_complaint(task)
    if not observed:
        return set()
    aliases = _copies(observed)
    defect, expected = values["defect"], values["expected_result"]
    if defect and not _COPY.search(defect) and (aliases or _LAYOUT.search(defect)):
        issues["defect"] = (
            "The issue reports unnecessary copies. Identify the redundant data movement "
            "to remove. Changing index spelling alone leaves those copies intact."
        )
    negative = re.search(r"\b(?:no|not|without|avoid|remove)\b|避免|消除|不再", expected, re.I)
    if expected and (
        (
            not negative
            and re.search(
                r"\b(?:retain|preserve|keep|require)\s+(?:the\s+)?(?:matrix\s+)?cop(?:ies|y)\b",
                expected,
                re.I,
            )
        )
        or (not negative and _copies(expected) & aliases)
        or (
            _LAYOUT.search(expected)
            and not re.search(
                r"\b(?:product|multiply|multiplication|sum|equals?|values?|calculation|compute\w*|numerical)\b|乘积|计算|数值",
                expected,
                re.I,
            )
        )
    ):
        issues["expected_result"] = (
            "Describe the independent calculation to preserve after removing the copies. "
            "Do not require a different indexing layout for the same copies."
        )
    if (
        aliases
        and re.search(r"\b(?:cse_subs|temporar(?:y|ies))\b", values["output"], re.I)
        and not re.search(r"\b(?:final|reduced|result\w*|cse_reduced)\b", values["output"], re.I)
    ):
        issues["output"] = "Describe the final computed output, including the reduced assignments."
    if predicate is None:
        return set()
    names = {
        dest.id: stmt.value.value
        for stmt in setup.body
        if isinstance(stmt, ast.Assign)
        for dest in stmt.targets
        if isinstance(dest, ast.Name)
        if isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str)
    }
    helpers = {f.name: f for f in setup.body if isinstance(f, ast.FunctionDef)}
    for field, text in _required_literals(predicate, names, helpers):
        if (_copies(text) & aliases) or text.strip().casefold() in {"copy", "copy("}:
            issues["goal"] = (
                f"The condition in {field} requires the copy reported as the defect. "
                "A correct output without "
                "those copies must be able to pass. Reject redundant assignments and "
                "independently compare the computed result."
            )
            return {field}
    return set()


def destinations(producers: set[ast.Call]) -> set[str]:
    """Literal assignment destinations only, without resolving any model expressions."""
    return {
        kw.value.value
        for call in producers
        for kw in call.keywords
        if kw.arg == "assign_to"
        and isinstance(kw.value, ast.Constant)
        and isinstance(kw.value.value, str)
        and kw.value.value.isidentifier()
    }


def scalar_only_parser(setup: ast.Module, producers: set[ast.Call], value: ast.expr) -> bool:
    """Detect a scalar-only branch for a literal generated array destination."""
    targets = destinations(producers)
    if not targets:
        return False
    called = {
        n.func.id
        for n in ast.walk(value)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
    }
    for fn in setup.body:
        if not isinstance(fn, ast.FunctionDef) or fn.name not in called:
            continue
        literals = {
            n.value
            for n in ast.walk(fn)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)
        }
        # An explicit indexed matcher or a prior split of the subscript
        # makes this ambiguous. Leave those parsers to runtime validation.
        if "[" in literals:
            continue
        for test in ast.walk(fn):
            if not (
                isinstance(test, ast.Compare)
                and len(test.ops) == 1
                and isinstance(test.ops[0], ast.Eq)
                and isinstance(test.left, ast.Name)
            ):
                continue
            key = test.comparators[0]
            if not (
                isinstance(key, ast.Constant)
                and isinstance(key.value, str)
                and key.value in targets
            ):
                continue
            if any(key.value in v and "[" in v for v in literals):
                continue
            if any(
                isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute)
                and n.func.attr in {"startswith", "match", "fullmatch", "partition"}
                and any(isinstance(arg, ast.Constant) and arg.value == key.value for arg in n.args)
                for n in ast.walk(fn)
            ):
                continue
            if any(
                isinstance(n, ast.Subscript)
                and isinstance(n.ctx, ast.Store)
                and isinstance(n.slice, ast.Constant)
                and n.slice.value == key.value
                for n in ast.walk(fn)
            ):
                return True
    return False
