"""Analyze a probe without running it. Only the sandbox evaluates instrumented code."""

import ast
import re

from ctxroute.orchestrator.assertion_checkpoint import EMITTER, output_functions
from ctxroute.orchestrator.output_goals import check_copy_goal, destinations, scalar_only_parser
from ctxroute.orchestrator.probe_preflight import ProbeValues, check_names


def _reads(expr: ast.AST, name: str = "actual") -> bool:
    return any(
        isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, ast.Load)
        for n in ast.walk(expr)
    )


def _name(call: ast.Call) -> str:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return ""


def _comparison(expr: ast.expr) -> tuple[ast.expr, ast.expr] | None:
    if isinstance(expr, ast.Compare) and len(expr.ops) == 1 and isinstance(expr.ops[0], ast.Eq):
        return expr.left, expr.comparators[0]
    if isinstance(expr, ast.Call) and _name(expr) in {"isclose", "allclose", "array_equal"}:
        if len(expr.args) >= 2:
            return expr.args[0], expr.args[1]
    return None


def _consumed(value: ast.expr, name: str) -> bool:
    """Look for a consumer of the generated artifact, excluding superficial conversions."""
    return any(
        isinstance(node, ast.Call)
        and _name(node) not in {"bool", "len", "type", "isinstance", "str", "repr"}
        and any(_reads(arg, name) for arg in node.args)
        for node in ast.walk(value)
    )


def _helper_checks(call: ast.Call, setup: ast.Module, generated: bool, name: str) -> list[ast.expr]:
    """Follow simple local assignments from a helper input to its returned comparison."""
    if not isinstance(call.func, ast.Name):
        return []
    for func in setup.body:
        if not isinstance(func, ast.FunctionDef) or func.name != call.func.id:
            continue
        # True means a raw artifact that still needs a consumer. Do not infer
        # dependencies through unrelated return values or recurse into other helpers.
        inputs = {
            param.arg: generated
            for arg, param in zip(call.args, func.args.args, strict=False)
            if _reads(arg, name)
        }
        checks: list[ast.expr] = []
        for stmt in func.body:
            if isinstance(stmt, ast.Assign):
                deps = [n for n in inputs if _reads(stmt.value, n)]
                raw = any(inputs[n] and not _consumed(stmt.value, n) for n in deps)
                for target in stmt.targets:
                    if isinstance(target, ast.Name):
                        inputs.pop(target.id, None)
                        if deps:
                            inputs[target.id] = raw
            if isinstance(stmt, ast.Return) and stmt.value is not None:
                for key, raw in inputs.items():
                    checks.extend(_result_checks(stmt.value, None, raw, key))
        return checks
    return []


def _result_checks(
    expr: ast.expr, setup: ast.Module | None, generated: bool, name: str = "actual"
) -> list[ast.expr]:
    """Locate the checks to witness at runtime. Every OR branch needs a check."""
    if isinstance(expr, ast.BoolOp):
        groups = [_result_checks(x, setup, generated, name) for x in expr.values]
        if isinstance(expr.op, ast.Or) and not all(groups):
            return []
        return [check for group in groups for check in group]
    pair = _comparison(expr)
    if pair:
        left, right = pair
        value, reference = (left, right) if _reads(left, name) else (right, left)
        if not _reads(value, name) or _reads(reference, name):
            return []
        shallow = {"bool", "len", "type", "isinstance"}
        if isinstance(value, ast.Call) and _name(value) in shallow:
            return []
        # The generated artifact must be consumed, not just compared as text.
        if generated and not _consumed(value, name):
            return []
        return [expr]
    if not isinstance(expr, ast.Call) or not _reads(expr, name):
        return []
    if _name(expr) == "all" and expr.args:
        gen = expr.args[0]
        if isinstance(gen, (ast.GeneratorExp, ast.ListComp)):
            # Mark the comparison inside iteration, never all() itself.
            checks = _result_checks(gen.elt, setup, generated, name)
            for g in gen.generators:
                if isinstance(g.target, ast.Name) and _reads(g.iter, name):
                    checks.extend(_result_checks(gen.elt, setup, generated, g.target.id))
            return checks
    return _helper_checks(expr, setup, generated, name) if setup is not None else []


def _producer_calls(root: ast.AST, setup: ast.Module, functions: set[str]) -> set[ast.Call]:
    """Find the API call sites reachable from this expression via local helpers."""
    helpers = {n.name: n for n in setup.body if isinstance(n, ast.FunctionDef)}
    pending = [root]
    result: set[ast.Call] = set()
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            # Defining an unused helper does not invoke its body.
            continue
        if isinstance(node, ast.Call):
            if not functions or _name(node) in functions:
                result.add(node)
            elif isinstance(node.func, ast.Name):
                # Expand each named module-level helper once, including recursive graphs.
                helper = helpers.pop(node.func.id, None)
                if helper:
                    pending.extend(helper.body)
        pending.extend(ast.iter_child_nodes(node))
    return result


def _discarded_result(setup: ast.Module, observed: ast.expr) -> bool:
    """CSE returns (temporary replacements, reduced outputs). The latter must be used."""
    calls = _producer_calls(setup, setup, {"cse"}) | _producer_calls(observed, setup, {"cse"})
    if not calls:
        return False
    for node in ast.walk(setup):
        if not isinstance(node, ast.Assign) or node.value not in calls:
            continue
        for target in node.targets:
            if isinstance(target, (ast.Tuple, ast.List)) and len(target.elts) == 2:
                reduced = target.elts[1]
                if isinstance(reduced, ast.Name) and not (
                    _reads(setup, reduced.id) or _reads(observed, reduced.id)
                ):
                    return True
    return False


_BAD_OUTPUT = re.compile(
    r"\b(?:actual|observed|current|incorrect|erroneous|buggy|wrong|following)\s+"
    r"(?:output|result|behavior)\b|\b(?:gives|produces|prints|outputs)\s*:?$"
    r"|(?:实际|错误|当前)(?:输出|结果|行为)",
    re.I,
)


def reported_output(text: str, task: str) -> bool:
    """Match whole observed lines under an explicit problem heading, never arbitrary excerpts."""
    example = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not example:
        return False
    source = task.replace("\r\n", "\n").replace("\r", "\n")
    for match in re.finditer(r"(?m)^" + re.escape(example) + r"[ \t]*$", source):
        before = source[: match.start()].rstrip()
        # The displayed result may be one section of a longer fenced transcript.
        if before.count("```") % 2:
            before = before.rsplit("```", 1)[0].rstrip()
        heading = before.split("\n")[-1]
        if _BAD_OUTPUT.search(heading) and not re.search(
            r"expected|desired|预期|期望", heading, re.I
        ):
            return True
    return False


def _copied_references(
    setup: ast.Module, predicate: ast.expr, checks: list[ast.expr], task: str
) -> set[str]:
    """Inspect literals and simple assignments used for the reference side of a comparison."""
    literals = {
        target.id: stmt.value.value
        for stmt in setup.body
        if isinstance(stmt, ast.Assign)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
        for target in stmt.targets
        if isinstance(target, ast.Name)
    }
    # A helper may name its input differently. Only inspect its comparisons
    # already traced to actual, never an arbitrary comparison in setup.
    helper_checks = set(checks).difference(ast.walk(predicate))
    copied: set[str] = set()
    pending: list[ast.AST] = [predicate, *helper_checks]
    while pending:
        node = pending.pop()
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            # A negative control such as "not (actual == bad)" is legitimate.
            continue
        pending.extend(ast.iter_child_nodes(node))
        if not isinstance(node, ast.expr):
            continue
        pair = _comparison(node)
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], ast.In):
            pair = node.left, node.comparators[0]
        if not pair:
            continue
        if node not in helper_checks and not any(_reads(item) for item in pair):
            continue
        for operand in pair:
            if _reads(operand):
                continue
            if isinstance(operand, ast.Name) and reported_output(
                literals.get(operand.id, ""), task
            ):
                copied.add("setup")
            if isinstance(operand, ast.Constant) and isinstance(operand.value, str):
                if reported_output(operand.value, task):
                    copied.add("setup" if node in helper_checks else "expect")
    return copied


def _expression(field: str, text: str, issues: dict[str, str]) -> ast.expr | None:
    if field in issues:
        return None
    try:
        value = ast.parse(text, mode="eval").body
        if field == "expect" and any(isinstance(n, ast.NamedExpr) for n in ast.walk(value)):
            issues[field] = "Do not assign names in expect. Compare the result directly."
        return value
    except (SyntaxError, ValueError, RecursionError):
        issues[field] = (
            f"Use one valid Python expression in {field}. Move definitions, imports, loops and "
            "assignments into setup. "
            + (
                "Use a single Boolean expression such as consume(actual) == expected. "
                "Define consume in setup. Do not assign intermediate results or use assert."
                if field == "expect"
                else "Call the final API or a setup helper here."
            )
        )
    if field == "expect":
        # A pasted program can reveal an unused oracle even though it is not a predicate.
        try:
            suite = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError):
            return None
        if any(
            isinstance(n, ast.Name) and n.id == "expected" and isinstance(n.ctx, ast.Store)
            for n in ast.walk(suite)
        ) and not _reads(suite, "expected"):
            issues["result"] = (
                "You defined expected but never read it. Compute the reference in setup and "
                "compare the final result derived from actual with expected in expect."
            )
    return None


def check_expressions(values: dict[str, str], task: str, issues: dict[str, str]) -> set[str]:
    """Report independent defects and identify which fields must be replaced."""
    try:
        setup = ast.parse(values["setup"])
    except (SyntaxError, ValueError, RecursionError):
        issues["setup"] = "Use valid Python imports, inputs and helpers in setup."
        setup = ast.Module(body=[], type_ignores=[])
    observed = _expression("observe", values["observe"], issues)
    predicate = _expression("expect", values["expect"], issues)
    invalid = check_names(values, setup, issues)
    functions = output_functions(task)
    generated = bool(EMITTER.search(task))
    producers: set[ast.Call] = _producer_calls(observed, setup, functions) if observed else set()
    invalid.update(check_copy_goal(task, values, setup, predicate, issues))
    if generated and observed and _discarded_result(setup, observed):
        issues["final_output"] = (
            "The second result of cse is unused. Emit the final reduced expressions as well "
            "as any required temporary assignments, then check their computed values."
        )
        invalid.add("setup")
    if functions and _producer_calls(setup, setup, functions):
        issues["setup"] = (
            "Do not precompute the final output in setup. Put that logic inside a helper "
            "and call the helper in observe."
        )
    if observed and not producers:
        target = " or ".join(sorted(functions)) or "the final output function"
        issues["producer"] = (
            f"observe must call {target} directly or via a helper defined in setup. "
            "Return the complete final output, including all result assignments."
        )
    if predicate:
        if not _reads(predicate) or any(
            (isinstance(node, ast.Name) and node.id == "actual" and isinstance(node.ctx, ast.Store))
            or (isinstance(node, ast.arg) and node.arg == "actual")
            for node in ast.walk(predicate)
        ):
            issues["actual"] = "expect must check the runner's actual without rebinding it."
        try:
            facts = ProbeValues(setup)
            if guards := facts.constant_guards(predicate):
                issues["constant_check"] = (
                    "A check always returns True. Test the reported defect on actual, "
                    "even when the independent calculation is correct."
                )
                invalid.update(guards)
            checks = _result_checks(predicate, setup, generated)
            copied = _copied_references(setup, predicate, checks, task)
            if copied:
                invalid.update(copied)
                source = " and ".join(sorted(copied))
                issues["reported_output"] = (
                    f"The reference in {source} copies the reported faulty output. Derive the "
                    "correct result independently from the public inputs. Check that the "
                    "defect disappears."
                )
            for check in checks:
                if (pair := _comparison(check)) is None or not _reads(check):
                    continue
                value, reference = pair if _reads(pair[0]) else pair[::-1]
                if (
                    generated
                    and facts.kind(reference) in {"matrix", "sequence"}
                    and scalar_only_parser(setup, producers, value)
                ):
                    issues["parser"] = (
                        "A scalar destination check misses indexed assignments. Parse the "
                        "actual emitted indices, collect every final element and reconstruct "
                        "the complete result in the reference shape."
                    )
                    invalid.add("setup")
                if problem := facts.result_problem(value, reference, generated):
                    issues["result"] = problem
                    invalid.add("setup")
                    break
            if not checks:
                how = (
                    "Define a consumer in setup. Evaluate the assignments in actual on concrete "
                    "inputs and compare their computed values, e.g. evaluate(actual, inputs) "
                    "== expected."
                    if generated
                    else "Compare the value of actual or a result derived from it "
                    "with an independent reference, e.g. actual == expected."
                )
                issues["result"] = "Check a positive property using an independent result. " + how
        except RecursionError:
            issues["expect"] = "Simplify the nested expect expression."
    return invalid


class _RecordEvaluation(ast.NodeTransformer):
    """Witness the producer itself, including calls inside a reached helper."""

    def __init__(self, producers: set[ast.Call], checks: list[ast.expr], generated: bool):
        self.producers = producers
        self.checks = set(checks)
        self.generated = generated
        self.in_expect = False

    def _record(self, kind: str, node: ast.expr) -> ast.expr:
        return ast.Call(
            func=ast.Name(id="_ctx_record", ctx=ast.Load()),
            args=[ast.Constant(kind), node],
            keywords=[],
        )

    def visit_Call(self, node: ast.Call) -> ast.expr:
        self.generic_visit(node)
        if node in self.producers:
            return self._record("producer", node)
        if node in self.checks:
            if self.generated:
                node.args.insert(0, node.func)
                node.func = ast.Name(id="_ctx_compare", ctx=ast.Load())
            return self._record("result", node)
        return node

    def visit_Compare(self, node: ast.Compare) -> ast.expr:
        self.generic_visit(node)
        if node not in self.checks:
            return node
        if not self.generated:
            return self._record("result", node)
        comparison = ast.Call(
            func=ast.Name(id="_ctx_compare", ctx=ast.Load()),
            args=[ast.Constant(None), node.left, node.comparators[0]],
            keywords=[],
        )
        return self._record("result", comparison)

    def visit_Name(self, node: ast.Name) -> ast.expr:
        if self.in_expect and node.id == "actual" and isinstance(node.ctx, ast.Load):
            return self._record("actual", node)
        return node


def instrument_probe(
    setup: str, observe: str, expect: str, task: str
) -> tuple[str, str, str, list[str]]:
    module = ast.parse(setup)
    observation = ast.parse(observe, mode="eval")
    predicate = ast.parse(expect, mode="eval")
    functions = output_functions(task) if task else set(EMITTER.findall(observe + "\n" + setup))
    calls = _producer_calls(observation, module, functions)
    generated = bool(EMITTER.search(task or (observe + "\n" + setup)))
    checks = _result_checks(predicate.body, module, generated)
    witness = _RecordEvaluation(calls, checks, generated)
    if any(node in calls or node in witness.checks for node in ast.walk(module)):
        witness.visit(module)
        setup = ast.unparse(module)
    witness.visit(observation)
    witness.in_expect = True
    witness.visit(predicate)
    return setup, ast.unparse(observation), ast.unparse(predicate), sorted(destinations(calls))
