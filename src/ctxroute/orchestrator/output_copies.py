"""Bind indexed copy complaints to data movement, independently of temporary names."""

import ast
import math
import re
from dataclasses import dataclass

from ctxroute.orchestrator.assertion_checkpoint import EMITTER
from ctxroute.orchestrator.output_goals import copy_complaint, indexed_copies


@dataclass(frozen=True)
class CopyRule:
    sizes: tuple[int, ...]
    temporaries: tuple[str, ...]

    def rewrite(self, expect: str) -> tuple[str, int]:
        """Only replace direct negative name tests in a required conjunction."""
        if not self.sizes:
            return expect, 0
        expr = ast.parse(expect, mode="eval").body
        if not isinstance(expr, ast.BoolOp) or not isinstance(expr.op, ast.And):
            return expect, 0
        count = 0
        terms: list[ast.expr] = []
        for term in expr.values:
            if isinstance(term, ast.UnaryOp) and isinstance(term.op, ast.Not):
                comparison, operator = term.operand, ast.In
            else:
                comparison, operator = term, ast.NotIn
            if (
                isinstance(comparison, ast.Compare)
                and len(comparison.ops) == 1
                and isinstance(comparison.ops[0], operator)
                and isinstance(comparison.left, ast.Constant)
                and isinstance(comparison.left.value, str)
                and isinstance(comparison.comparators[0], ast.Name)
                and comparison.comparators[0].id == "actual"
                and (match := re.fullmatch(r"(\w+)\s*\[?", comparison.left.value.strip()))
                and match[1] in self.temporaries
            ):
                if count == 0:
                    terms.append(ast.Name(id="_ctx_copy_ok", ctx=ast.Load()))
                count += 1
            else:
                terms.append(term)
        if not count:
            return expect, 0
        expr.values = terms
        return ast.unparse(expr if len(terms) > 1 else terms[0]), count


def copy_rule(task: str) -> CopyRule:
    """Use dense input extents in the public transcript, never the names as the oracle."""
    groups: dict[tuple[str, str], set[tuple[int, ...]]] = {}
    if EMITTER.search(task):
        for dest, src, index in indexed_copies(copy_complaint(task)):
            groups.setdefault((dest, src), set()).add(index)
    written = {dest for dest, _ in groups}
    sizes: set[int] = set()
    temporaries: set[str] = set()
    for (dest, src), slots in groups.items():
        if src in written or len(slots) < 2 or len({len(index) for index in slots}) != 1:
            continue
        if math.prod(max(axis) + 1 for axis in zip(*slots, strict=True)) == len(slots):
            sizes.add(len(slots))
            temporaries.add(dest)
    return CopyRule(tuple(sorted(sizes)), tuple(sorted(temporaries)))


# This program is sent to the task sandbox. It reads assignment text, never evaluates it.
COPY_CHECK = r"""
def _ctx_copies(text, sizes, targets):
    import re
    from functools import reduce
    from operator import mul

    def ref(token):
        match = re.fullmatch(r'([A-Za-z_]\w*)\s*((?:\[\s*\d+\s*\]\s*)*)', token.strip())
        if match:
            return match[1], tuple(map(int, re.findall(r'\d+', match[2])))

    if not isinstance(text, str):
        raise ValueError('Expected generated assignments for the copy check')
    text = re.sub(r'/\*.*?\*/|//[^\n]*', '', text, flags=re.S)
    origins = {}
    for stmt in re.split(r'[;\n]', text):
        left, sep, right = stmt.partition('=')
        dest = ref(left)
        if not sep or not dest or right.startswith('='):
            continue
        # A scalar may forward an input element. Arithmetic breaks the chain.
        src = ref(right)
        origins[dest] = origins.get(src, src)
    if not any(idx and (not targets or name in targets) for name, idx in origins):
        raise ValueError('Missing indexed final assignments for the copy check')
    groups = {}
    for (dest, index), origin in origins.items():
        if not index or dest in targets or not origin:
            continue
        src, source_index = origin
        if dest != src and index == source_index:
            groups.setdefault((dest, src), set()).add(index)
    copies = []
    for (dest, src), slots in groups.items():
        if len(slots) not in sizes or len(set(map(len, slots))) != 1:
            continue
        extent = reduce(mul, (max(axis) + 1 for axis in zip(*slots)), 1)
        if extent == len(slots):
            copies.append((dest, src, extent))
    return sorted(copies)
"""
