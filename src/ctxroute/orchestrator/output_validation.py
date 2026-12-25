"""Validate one public output proposal without evaluating any model expressions."""

from dataclasses import dataclass
from typing import Any, cast

from ctxroute.orchestrator.assertion_checkpoint import CODE_FIELDS, DESCRIPTIONS, QUOTE_HELP
from ctxroute.orchestrator.output_expressions import check_expressions, reported_output
from ctxroute.orchestrator.output_predicate import normalize_expect


class ProbeValidationError(ValueError):
    """Independent defects that can be corrected together in one proposal."""

    def __init__(self, issues: dict[str, str], accepted: dict[str, str] | None = None):
        self.issues = issues
        self.accepted = accepted or {}
        super().__init__(describe_issues(issues))


@dataclass
class FormatFailures:
    """Count stalls against a monotone best draft within a rejected action sequence."""

    count: int = 0
    _best: tuple[frozenset[str], frozenset[str]] | None = None

    @property
    def has_draft(self) -> bool:
        return self._best is not None

    def reject(self, error: ValueError) -> bool:
        self.count += 1
        if not isinstance(error, ProbeValidationError) or "duplicate_probe" in error.issues:
            return False
        fields = frozenset(error.accepted)
        issues = frozenset(error.issues)
        if self._best is None:
            self._best = fields, issues
            return False
        saved, remaining = self._best
        # A syntax error can hide other defects. An exchange of issue keys
        # alone, or returning to a previously achieved draft, earns no credit.
        if not (
            fields >= saved
            and (issues < remaining or (fields > saved and len(issues) <= len(remaining)))
        ):
            return False
        self._best = fields, issues
        self.count = 0
        return True


def describe_issues(issues: dict[str, str]) -> str:
    return " ".join(f"[{key}] {message}" for key, message in issues.items())


def _lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _lines(task: str) -> list[str]:
    # Count interior blank lines, but a terminal newline adds no selectable row.
    return _lf(task).removesuffix("\n").split("\n")


def numbered_issue(task: str) -> str:
    return "\n".join(f"L{n} | {line}" for n, line in enumerate(_lines(task), 1))


def _quote(data: dict[str, Any], task: str, issues: dict[str, str]) -> str:
    lines = _lines(task)
    if ("quote" in data) == ("quote_lines" in data):
        issues["quote"] = "Choose exactly one source. " + QUOTE_HELP
        return ""
    if "quote_lines" in data:
        raw_span = data["quote_lines"]
        span = cast(list[object], raw_span) if isinstance(raw_span, list) else []
        if (
            len(span) == 2
            and type(span[0]) is int
            and type(span[1]) is int
            and 1 <= span[0] <= span[1] <= len(lines)
        ):
            quote = "\n".join(lines[span[0] - 1 : span[1]])
            if quote.strip() and "\x00" not in quote:
                return quote
        issues["quote"] = f"Select nonblank issue text within L1–L{len(lines)}. " + QUOTE_HELP
        return ""
    raw = data["quote"]
    quote = _lf(raw) if isinstance(raw, str) else ""
    if quote.strip() and "\x00" not in quote and quote in _lf(task):
        return quote
    # A formatting difference can suggest a line, never establish evidence.
    matches = [
        n for n, line in enumerate(lines, 1) if quote.strip() and line.replace("`", "") == quote
    ]
    hint = QUOTE_HELP
    if len(matches) == 1:
        hint = f'Use "quote_lines":[{matches[0]},{matches[0]}] in place of quote.'
    issues["quote"] = "Quote exact issue text including punctuation and Markdown. " + hint
    return ""


def _accepted(values: dict[str, str], issues: dict[str, str], rejected: set[str]) -> dict[str, str]:
    """Only carry forward fields whose own checks and dependencies passed."""
    invalid = set(issues) | rejected
    if "producer" in issues:
        invalid.add("observe")
    if "actual" in issues or "result" in issues:
        invalid.add("expect")
    if "fields" in issues:
        invalid.update(CODE_FIELDS)
    return {name: value for name, value in values.items() if name not in invalid}


def validate_output(data: dict[str, Any], task: str) -> dict[str, str]:
    issues: dict[str, str] = {}
    fields = (*DESCRIPTIONS, *CODE_FIELDS)
    if data.keys() - {*fields, "quote", "quote_lines"}:
        issues["fields"] = "Remove extra fields from verify_output."
    values = {"quote": _quote(data, task, issues)}
    for field in fields:
        value = data.get(field)
        if (
            not isinstance(value, str)
            or "\x00" in value
            or (field != "setup" and not value.strip())
            or (
                field in DESCRIPTIONS
                and value.strip().casefold() in {*DESCRIPTIONS.values(), "expected final result"}
            )
        ):
            if field in DESCRIPTIONS:
                issues[field] = f"Describe the {DESCRIPTIONS[field]} in {field} for this issue."
            else:
                issues[field] = f"Supply {field} as text without null characters."
            value = ""
        values[field] = value
    defect = " ".join(values["defect"].casefold().split())
    if defect and defect == " ".join(values["expected_result"].casefold().split()):
        issues["expected_result"] = (
            "expected_result repeats the defect. State what must compute correctly after repair."
        )
    if reported_output(values["expected_result"], task):
        issues["expected_result"] = (
            "Describe the correct calculation instead of copying the observed faulty output."
        )
    values["expect"] = normalize_expect(values["expect"], values["setup"])
    rejected = check_expressions(values, task, issues)
    if issues:
        raise ProbeValidationError(issues, _accepted(values, issues, rejected))
    return values
