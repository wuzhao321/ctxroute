"""Conservative identity for repeated read-only searches. Never execute or rewrite a command."""

import ast
import hashlib
import re
import shlex
from typing import NamedTuple


class Search(NamedTuple):
    key: str
    kind: str


def _read_only(tree: ast.Module) -> bool:
    """Recognize literal file scans, excluding imports of project code and shell actions."""
    read = printed = False
    paths = {
        t.id
        for s in tree.body
        if isinstance(s, ast.Assign)
        for t in s.targets
        if isinstance(t, ast.Name)
        if isinstance(s.value, ast.Constant) and isinstance(s.value.value, str)
    }
    for node in ast.walk(tree):
        if isinstance(
            node,
            (
                ast.FunctionDef,
                ast.ClassDef,
                ast.AsyncFunctionDef,
                ast.Lambda,
                ast.Delete,
                ast.Raise,
                ast.Assert,
                ast.Await,
                ast.Yield,
            ),
        ):
            return False
        if isinstance(node, ast.Import) and any(
            n.name not in {"re", "pathlib"} or n.asname for n in node.names
        ):
            return False
        if isinstance(node, ast.ImportFrom) and (
            node.level
            or node.module != "pathlib"
            or any(n.name != "Path" or n.asname for n in node.names)
        ):
            return False
        if isinstance(node, (ast.Attribute, ast.Subscript)) and isinstance(node.ctx, ast.Store):
            return False
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name):
            name = node.func.id
            if name == "print":
                if any(k.arg in (None, "file") for k in node.keywords):
                    return False
                printed = True
            elif name in {"open", "Path"}:
                if not node.args:
                    return False
                arg = node.args[0]
                if not (
                    (isinstance(arg, ast.Constant) and isinstance(arg.value, str))
                    or (isinstance(arg, ast.Name) and arg.id in paths)
                ):
                    return False
                if name == "open":
                    if len(node.args) > 2 or any(
                        k.arg not in ("mode", "encoding", "errors") for k in node.keywords
                    ):
                        return False
                    modes = [*node.args[1:], *(k.value for k in node.keywords if k.arg == "mode")]
                    if any(
                        not isinstance(m, ast.Constant) or m.value not in ("r", "rt", "rb")
                        for m in modes
                    ):
                        return False
                    read = True
            elif name not in {
                "enumerate",
                "range",
                "len",
                "str",
                "int",
                "any",
                "all",
                "list",
                "sorted",
            }:
                return False
        elif isinstance(node.func, ast.Attribute):
            if node.func.attr == "read_text":
                read = True
            elif node.func.attr not in {
                "read",
                "readlines",
                "split",
                "splitlines",
                "strip",
                "lower",
                "startswith",
                "endswith",
                "search",
                "match",
                "findall",
                "compile",
            }:
                return False
        else:
            return False
    return read and printed


def source_search(command: str) -> Search | None:
    """Normalize syntax only. Literal strings, file names, flags and interpreter are significant."""
    command = command.strip()
    try:
        here = re.fullmatch(
            r"(python3?)(?:[ \t]+-)?[ \t]*<<[ \t]*(['\"]?)(\w+)\2[ \t]*\n(.*)\n\3", command, re.S
        )
        if here:
            interpreter, quote, delimiter, source = here.groups()
            if delimiter in source.splitlines() or (not quote and any(c in source for c in "$\\`")):
                return None
        else:
            if any(c in command for c in "$`"):
                return None
            words = shlex.split(command)
            if len(words) == 3 and words[0] in {"python", "python3"} and words[1] == "-c":
                # Treat only a single quoted program as Python, never trailing shell syntax.
                if not re.fullmatch(r"""python3?\s+-c\s+(?:'[^']*'|"(?:\\.|[^"\\])*")""", command):
                    return None
                interpreter, _, source = words
            else:
                # Leave dynamic shell expansions, pipelines and redirects untouched.
                unquoted = re.sub(r''''[^']*'|"(?:\\.|[^"\\])*"''', "X", command)
                if "\n" in command or any(c in unquoted for c in "|;&<>*?{}()[]\\~"):
                    return None
                if re.search(r"\S#", unquoted):
                    return None
                words = shlex.split(command, comments=True)
                if not words:
                    return None
                if words[0] in {"rg", "grep"} or words[:2] == ["git", "grep"]:
                    if any(w.startswith(("--pre", "--open-files-in-pager", "-O")) for w in words):
                        return None
                    kind = "grep"
                elif words[0] in {"cat", "head", "tail"} or (
                    words[:2] == ["sed", "-n"]
                    and len(words) >= 4
                    and re.fullmatch(r"\d+(,\d+)?p", words[2])
                    and not any(w.startswith("-") for w in words[3:])
                ):
                    kind = "view"
                else:
                    return None
                return Search(hashlib.sha256(repr(words).encode()).hexdigest(), kind)
        tree = ast.parse(source)
        if _read_only(tree):
            signature = interpreter + " " + ast.dump(tree, include_attributes=False)
            return Search(hashlib.sha256(signature.encode()).hexdigest(), "python")
    except (SyntaxError, ValueError, RecursionError):
        return None
    return None
