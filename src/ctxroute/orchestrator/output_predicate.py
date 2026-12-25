"""Reduce a narrow assignment prefix to one expression, without executing model code."""

import ast
import builtins
import symtable


def _uses(tree: ast.AST, name: str) -> list[ast.Name]:
    return [n for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id == name]


def _inline(suite: ast.Module, setup: str) -> ast.expr | None:
    # Only an alias of actual and/or one single-use result. No changes to scope,
    # order of evaluation, or short-circuiting of calls are permitted.
    if len(suite.body) not in (2, 3) or not isinstance(suite.body[-1], ast.Expr):
        return None
    if any(
        isinstance(n, (ast.NamedExpr, ast.Lambda, ast.comprehension, ast.Yield, ast.Await))
        for n in ast.walk(suite)
    ):
        return None
    predicate = suite.body[-1].value
    scope = symtable.symtable(setup, "setup", "exec")
    reserved = set(scope.get_identifiers()) | set(vars(builtins)) | {"actual"}
    for i, stmt in enumerate(suite.body[:-1]):
        if not isinstance(stmt, ast.Assign) or len(stmt.targets) != 1:
            return None
        target = stmt.targets[0]
        if not isinstance(target, ast.Name) or target.id in reserved or target.id.startswith("_"):
            return None
        reserved.add(target.id)
        uses = _uses(suite, target.id)
        if i == 0 and isinstance(stmt.value, ast.Name) and stmt.value.id == "actual":
            if len(uses) < 2 or any(isinstance(n.ctx, ast.Store) and n is not target for n in uses):
                return None
            for use in uses:
                if isinstance(use.ctx, ast.Load):
                    use.id = "actual"
            continue
        if (
            i != len(suite.body) - 2
            or not isinstance(stmt.value, ast.Call)
            or not _uses(stmt.value, "actual")
            or len(uses) != 2
        ):
            return None
        first = predicate
        while isinstance(first, ast.BoolOp) and isinstance(first.op, ast.And):
            first = first.values[0]
        if not (
            isinstance(first, ast.Compare)
            and len(first.ops) == 1
            and isinstance(first.ops[0], ast.Eq)
            and isinstance(first.left, ast.Name)
            and first.left.id == target.id
        ):
            return None
        first.left = stmt.value
    return predicate


def normalize_expect(source: str, setup: str) -> str:
    """Keep unsupported drafts intact so normal validation can explain every defect."""
    try:
        suite = ast.parse(source)
        if (expr := _inline(suite, setup)) is not None:
            return ast.unparse(expr)
    except (SyntaxError, ValueError, RecursionError):
        pass
    return source
