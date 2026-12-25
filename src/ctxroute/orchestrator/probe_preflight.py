"""Static checks on public output probes. Never import or run the submitted program."""

import ast
import builtins
import hashlib
import json
import symtable
from collections.abc import Mapping

from ctxroute.orchestrator.assertion_checkpoint import CODE_FIELDS
from ctxroute.orchestrator.output_copies import CopyRule
from ctxroute.orchestrator.output_predicate import normalize_expect


def code_fingerprint(data: Mapping[str, object], rule: CopyRule | None = None) -> str | None:
    """A retry key only. Execution evidence still uses the complete original probe."""
    trees: list[str] = []
    for field in CODE_FIELDS:
        source = data.get(field)
        if not isinstance(source, str):
            return None
        try:
            if field == "expect" and isinstance(setup := data.get("setup"), str):
                source = normalize_expect(source, setup)
                if rule:
                    source, _ = rule.rewrite(source)
            tree = ast.parse(source, mode="exec" if field == "setup" else "eval")
            trees.append(ast.dump(tree, include_attributes=False))
        except (SyntaxError, ValueError, RecursionError):
            return None
    return hashlib.sha256(json.dumps(trees).encode()).hexdigest()


def _globals(table: symtable.SymbolTable) -> set[str]:
    names = {s.get_name() for s in table.get_symbols() if s.is_referenced() and s.is_global()}
    for child in table.get_children():
        names.update(_globals(child))
    return names


def check_names(values: dict[str, str], setup: ast.Module, issues: dict[str, str]) -> set[str]:
    """Use Python's scope rules, including aliases, nested functions and comprehensions."""
    if "setup" in issues:
        return set()
    if any(isinstance(n, ast.ImportFrom) and n.names[0].name == "*" for n in setup.body):
        # No imports on the host. Star exports cannot be enumerated statically.
        return set()
    known = set(vars(builtins)) | {"__file__", "__annotations__"}
    unresolved: dict[str, list[str]] = {}
    for field in CODE_FIELDS:
        if field in issues:
            continue
        try:
            table = symtable.symtable(values[field], field, "exec" if field == "setup" else "eval")
            bound = {
                s.get_name() for s in table.get_symbols() if s.is_assigned() or s.is_imported()
            }
            # The runner binds actual only after the observation has completed.
            if field == "expect":
                known.add("actual")
            missing = _globals(table) - known - bound
        except (SyntaxError, ValueError, RecursionError):
            issues[field] = f"Use valid Python scopes in {field}."
            continue
        known.update(bound)
        if missing:
            unresolved[field] = sorted(missing)
    if unresolved:
        details = ". ".join(f"{field}: {', '.join(names)}" for field, names in unresolved.items())
        issues["undefined"] = (
            f"Undefined names in {details}. Define or import them in setup, or use existing "
            "names. Only actual is supplied by the runner in expect."
        )
    return set(unresolved)


def _bindings(body: list[ast.stmt]) -> dict[str, ast.expr]:
    bindings: dict[str, ast.expr] = {}
    for statement in body:
        if isinstance(statement, ast.Assign):
            for target in statement.targets:
                if isinstance(target, ast.Name):
                    bindings[target.id] = statement.value
        elif (
            isinstance(statement, ast.AnnAssign)
            and statement.value
            and isinstance(statement.target, ast.Name)
        ):
            bindings[statement.target.id] = statement.value
    return bindings


class ProbeValues:
    """Follow simple assignments and unambiguous return values. Unknowns stay unknown."""

    def __init__(self, setup: ast.Module):
        self.bindings = _bindings(setup.body)
        self.helpers = {f.name: f for f in setup.body if isinstance(f, ast.FunctionDef)}

    def kind(self, node: ast.expr, scope: dict[str, ast.expr] | None = None, depth: int = 0) -> str:
        if depth >= 12:
            return ""
        bindings = self.bindings if scope is None else scope
        if isinstance(node, ast.Name):
            if node.id == "actual":
                return "actual"
            if node.id in bindings:
                return self.kind(bindings[node.id], bindings, depth + 1)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool):
                return str(node.value)
            return "constant"
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
            if any(isinstance(x, ast.Constant) and x.value is True for x in node.values):
                return "True"
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return {"False": "True", "True": "False"}.get(
                self.kind(node.operand, bindings, depth + 1), ""
            )
        if (
            isinstance(node, ast.Compare)
            and len(node.ops) == 1
            and isinstance(node.ops[0], (ast.Eq, ast.Is))
            and isinstance(node.left, ast.Name)
            and isinstance(node.comparators[0], ast.Name)
            and node.left.id == node.comparators[0].id
        ):
            return "True"
        if isinstance(node, (ast.Dict, ast.DictComp)):
            return "mapping"
        if isinstance(node, (ast.List, ast.Tuple, ast.ListComp)):
            return "sequence"
        if not isinstance(node, ast.Call):
            return ""
        return self._call_kind(node, bindings, depth)

    def _call_kind(self, node: ast.Call, bindings: dict[str, ast.expr], depth: int) -> str:
        if isinstance(node.func, ast.Attribute):
            if node.func.attr in {"Matrix", "ImmutableMatrix", "MutableDenseMatrix"}:
                return "matrix"
            return ""
        if not isinstance(node.func, ast.Name):
            return ""
        name = node.func.id
        helper = self.helpers.get(name)
        alias = bindings.get(name)
        if helper is not None:
            # A conditional return may be legitimate. Do not infer it from one branch.
            returns = [n for n in ast.walk(helper) if isinstance(n, ast.Return)]
            if returns and all(
                isinstance(r.value, ast.Constant) and r.value.value is True for r in returns
            ):
                return "True"
            if len(returns) != 1 or returns[0] not in helper.body or returns[0].value is None:
                return ""
            result = returns[0].value
            args = helper.args
            local = _bindings(helper.body)
        elif isinstance(alias, ast.Lambda):
            result, args, local = alias.body, alias.args, {}
        elif name in {"bool", "len", "type", "isinstance", "str", "repr"}:
            return "shallow"
        elif name == "dict":
            return "mapping"
        elif name in {"Matrix", "ImmutableMatrix", "MutableDenseMatrix"}:
            return "matrix"
        else:
            return ""
        params = [*args.posonlyargs, *args.args]
        supplied = {p.arg: a for p, a in zip(params, node.args, strict=False)}
        supplied.update({k.arg: k.value for k in node.keywords if k.arg is not None})
        # A helper that accepts actual but never reads its parameter cannot
        # establish a result dependency simply by being called with actual.
        inputs = {
            param
            for param, arg in supplied.items()
            if isinstance(arg, ast.Name) and arg.id == "actual"
        }
        nested = {**bindings, **supplied, **local}
        output = self.kind(result, nested, depth + 1)
        if (
            inputs
            and output != "True"
            and not any(
                isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id in inputs
                for n in ast.walk(helper or result)
            )
        ):
            return "unrelated"
        return output

    def constant_guards(self, expr: ast.expr) -> set[str]:
        """Identify invalid fields without treating actual == True as a constant check."""
        if isinstance(expr, ast.BoolOp):
            return {field for x in expr.values for field in self.constant_guards(x)}
        if self.kind(expr) == "True":
            return {"setup" if isinstance(expr, (ast.Name, ast.Call)) else "expect"}
        return set()

    def result_problem(self, value: ast.expr, reference: ast.expr, generated: bool) -> str | None:
        actual = self.kind(value)
        if actual in {"constant", "True", "False", "unrelated"} or (
            generated and actual in {"actual", "shallow"}
        ):
            return "Compute a value from actual instead of returning a constant or raw output."
        if actual == "mapping" and self.kind(reference) in {"matrix", "sequence", "constant"}:
            return (
                "The consumer returns a dictionary of intermediates. Extract and assemble "
                "the final values in the same shape as the independent reference."
            )
        return None
