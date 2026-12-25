"""An issue-grounded behavior check, executed only through the task sandbox."""

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from typing import Any, Literal, cast

from ctxroute.domain import Action, Observation
from ctxroute.orchestrator.assertion_checkpoint import (
    CODE_FIELDS,
    DESCRIPTIONS,
    EMITTER,
    OUTPUT_RULES,
    QUOTE_HELP,
    AssertionCheckpoint,
    output_schema,
)
from ctxroute.orchestrator.output_copies import COPY_CHECK, CopyRule, copy_rule
from ctxroute.orchestrator.output_expressions import instrument_probe
from ctxroute.orchestrator.output_validation import (
    ProbeValidationError,
    describe_issues,
    validate_output,
)
from ctxroute.orchestrator.probe_preflight import code_fingerprint
from ctxroute.orchestrator.progress import ProgressTracker
from ctxroute.orchestrator.source_decision import production_patch

OUTPUT_PROMPT = (
    " Before editing, use verify_output to check the final user-visible result described "
    "by the public issue. Use only that issue and the visible repository. "
    + QUOTE_HELP
    + " Replace the example line numbers, names and descriptions with real ones. "
    + OUTPUT_RULES
    + " For generated code include the final assignments and evaluate actual on concrete inputs. "
    "Parse every result index in the emitted layout, including in the buggy output. "
    "Compare the complete numeric result FIRST, before any guard that might short-circuit. "
    "A transcript of the bug is not a reference calculation. On rejection, send only the "
    "fields requested by NEXT ACTION. Validated issue evidence is retained. Keep checks read-only. "
    "A false predicate with a completed comparison on the unchanged base freezes the check. "
    "It reruns automatically "
    "after edits. Inspect failures, repair the implementation and run focused regression "
    "tests before submit. Never weaken the check or change the expected result."
)

Outcome = Literal["passed", "failed", "not_run"]

# Sent as source to the sandbox only. Never evaluate a model's consumer on the host.
_NUMERIC_CHECK = r"""
def _ctx_slots(text, targets):
    import re
    if not isinstance(text, str):
        return 0
    # Only count concrete C-style destinations named by the producer. Ignore
    # arbitrary temporaries and subscripted reads on the right-hand side.
    slots = set()
    for name in targets:
        pattern = r'(?:^|[;\n])\s*' + re.escape(name) + r'\s*((?:\[\s*\d+\s*\]\s*)+)=(?!=)'
        for indices in re.findall(pattern, text):
            slots.add((name, tuple(re.findall(r'\d+', indices))))
    return len(slots)

def _ctx_shape(value):
    from numbers import Number
    if isinstance(value, bool):
        raise ValueError('Expected a numeric result, received a boolean')
    if isinstance(value, Number) or getattr(value, 'is_number', False) is True:
        return ()
    if hasattr(value, 'tolist'):
        value = value.tolist()
    if isinstance(value, dict) and value:
        return {k: _ctx_shape(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)) and value:
        child = _ctx_shape(value[0])
        if any(_ctx_shape(v) != child for v in value[1:]):
            raise ValueError('Incomplete or ragged numeric result')
        return (len(value), child)
    raise ValueError('Missing or unparsed result. Collect every emitted numeric assignment')

def _ctx_size(shape):
    if isinstance(shape, dict):
        return sum(_ctx_size(item) for item in shape.values())
    return shape[0] * _ctx_size(shape[1]) if shape else 1

def _ctx_compare(fn, left, right, *args, **kwargs):
    global _ctx_compared
    shape = _ctx_shape(left)
    if shape != _ctx_shape(right):
        raise ValueError('Result shape mismatch. Parse all indices into the reference shape')
    result = left == right if fn is None else fn(left, right, *args, **kwargs)
    _ctx_compared += _ctx_size(shape)
    return result
"""


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _diagnostic(obs: Observation, outcome: str) -> str:
    if outcome == "passed":
        return "already passed on the unchanged base"
    for line in reversed(obs.output.splitlines()):
        if re.match(r"^\w*(?:Error|Exception):", line):
            return line[:180]
    return "did not produce a valid predicate result"


@dataclass(frozen=True)
class OutputProbe:
    quote: str
    output: str
    defect: str
    expected_result: str
    setup: str
    observe: str
    expect: str

    @classmethod
    def parse(cls, data: dict[str, Any], task: str) -> "OutputProbe":
        fields = validate_output(data, task)
        rule = copy_rule(task)
        if rule.sizes:
            return _IndexedProbe(**fields, rule=rule)
        return cls(**fields)

    def _rule(self, task: str) -> CopyRule:
        return copy_rule(task)

    @property
    def fingerprint(self) -> str:
        return _digest(json.dumps(asdict(self), sort_keys=True))

    def _generated(self, task: str) -> bool:
        return bool(EMITTER.search(task or (self.observe + "\n" + self.setup)))

    def command(self, task: str = "") -> str:
        # No probe code is executed on the host. A quoted, content-specific
        # delimiter keeps multi-line setup and expressions within Python stdin.
        end = "CTXROUTE_" + self.fingerprint
        # An empty comprehension can skip the emitter entirely, making all(...)
        # or a negative substring test pass without producing any assignments.
        require_output = (
            "if actual is None or (isinstance(actual, (str, bytes, tuple, list, dict)) "
            "and not actual):\n"
            "    raise ValueError('No generated output was observed')\n"
            if self._generated(task)
            else ""
        )
        try:
            rule = self._rule(task)
            effective, _ = rule.rewrite(self.expect)
            setup, observe, expect, targets = instrument_probe(
                self.setup, self.observe, effective, task
            )
        except (SyntaxError, ValueError, RecursionError) as exc:
            raise ProbeValidationError(
                {"setup": "Simplify the Python expressions and helpers."}
            ) from exc
        coverage = (
            f"if _ctx_compared < _ctx_slots(actual, {targets!r}):\n"
            "    raise ValueError('Incomplete result comparison. Parse all final indices')\n"
            if targets and self._generated(task)
            else ""
        )
        copy_check = copy_verdict = ""
        if rule.sizes:
            copy_check = (
                f"{COPY_CHECK}\n"
                f"_ctx_redundant = _ctx_copies(actual, {rule.sizes!r}, {targets!r})\n"
                "_ctx_copy_ok = not _ctx_redundant\n"
                "print('Redundant copies (destination, input, elements):', _ctx_redundant)\n"
            )
            copy_verdict = (
                "_verified = _verified and _ctx_copy_ok\n"
                f"print('{end}:' + ('COPY_FREE' if _ctx_copy_ok else 'COPIES'))\n"
            )
        script = (
            f"{setup}\n"
            f"{_NUMERIC_CHECK if self._generated(task) else ''}\n"
            "_ctx_seen = set()\n"
            "def _ctx_record(kind, value):\n"
            "    _ctx_seen.add(kind)\n"
            "    return value\n"
            f"actual = (\n{observe}\n)\n"
            "print('Final output:', repr(actual)[:1200])\n"
            f"{require_output}"
            "if 'producer' not in _ctx_seen:\n"
            "    raise ValueError('observe did not execute the final output function')\n"
            "_ctx_seen.discard('result')\n"
            f"{copy_check}"
            "_ctx_compared = 0\n"
            f"_verified = (\n{expect}\n)\n"
            "if 'result' not in _ctx_seen:\n"
            "    raise ValueError('No result comparison ran. Compare before any defect guard')\n"
            "if 'actual' not in _ctx_seen:\n"
            "    raise ValueError('expect did not read actual')\n"
            "if type(_verified) is not bool:\n"
            "    raise TypeError('expect must return a boolean')\n"
            f"{coverage}"
            f"{copy_verdict}"
            f"print('{end}:COMPARED')\n"
            f"print('{end}:' + ('PASS' if _verified else 'FAIL'))\n"
            "raise SystemExit(0 if _verified else 1)\n"
        )
        if end in script.splitlines():
            raise ValueError("Invalid output probe delimiter")
        return f"python - <<'{end}'\n{script}{end}"

    def outcome(self, obs: Observation, task: str = "") -> Outcome:
        if obs.timed_out or obs.output_limited:
            return "not_run"
        marker = "CTXROUTE_" + self.fingerprint + ":"
        lines = obs.output.rstrip().rsplit("\n", 3)
        if self._generated(task) and (len(lines) < 2 or lines[-2] != marker + "COMPARED"):
            return "not_run"
        last = lines[-1]
        if self._rule(task).sizes and (
            len(lines) < 3
            or lines[-3] not in {marker + "COPY_FREE", marker + "COPIES"}
            or (lines[-3] == marker + "COPIES" and last == marker + "PASS")
        ):
            return "not_run"
        if last == marker + "PASS" and obs.exit_code == 0:
            return "passed"
        if last == marker + "FAIL" and obs.exit_code == 1:
            return "failed"
        return "not_run"


@dataclass(frozen=True)
class _IndexedProbe(OutputProbe):
    """Bind public extents to the fingerprint, including when replayed without task text."""

    rule: CopyRule

    def _rule(self, task: str) -> CopyRule:
        return self.rule


class TaskOutput:
    """Freeze a failing public example and bind later results to observed patch bytes."""

    def __init__(self, task: str) -> None:
        self.task = task
        self.checkpoint = AssertionCheckpoint(task)
        self.copy_rule = copy_rule(task)
        self.name_guards_replaced = 0
        self.probe: OutputProbe | None = None
        self.quote_lines: list[int] | None = None
        self.issues: dict[str, str] = {}
        self.retained: dict[str, str] = {}
        self.reused: list[str] = []
        self.ignored_replacements: list[str] = []
        self.baseline_step: int | None = None
        self.outcome: Outcome = "not_run"
        self.checked_patch = ""
        self.pending = False
        self.evidence: list[dict[str, Any]] = []
        self._attempts: dict[str, tuple[int, str]] = {}
        self.code_sha256: str | None = None
        self.duplicate_of: int | None = None
        self.expect_normalized = False

    def proposal(self, text: str, patch_present: bool, *, step: int = 1) -> Action | None:
        try:
            raw: object = json.loads(text)
        except json.JSONDecodeError:
            return None  # Leave the existing protocol parser in charge of malformed JSON.
        if not isinstance(raw, dict):
            return None
        data = cast(dict[str, Any], raw)
        if data.get("tool") != "verify_output":
            return None
        if self.baseline_step is not None:
            raise ValueError("The original output check is frozen and reruns automatically")
        if patch_present:
            raise ValueError("Establish the failing output on the unchanged base before editing")
        self.checkpoint.request(step, "probe")
        data.pop("tool")
        self.reused = []
        self.ignored_replacements = []
        # A retry may omit any validated field. Previously grounded metadata
        # wins over a rewritten quote or a template label. Code may need to
        # change together (for example, moving a loop from expect to setup).
        for field, value in self.retained.items():
            if field in CODE_FIELDS and field in data:
                continue
            if field == "quote" and "quote_lines" in data:
                if data.pop("quote_lines") != self.quote_lines:
                    self.ignored_replacements.append("quote_lines")
            if field in data and data[field] != value:
                self.ignored_replacements.append(field)
            data[field] = value
            self.reused.append(field)
        if "quote" not in self.retained:
            self.quote_lines = data.get("quote_lines")
        # Check merged code, independently of the metadata and the exact-byte
        # fingerprint that binds a frozen check to its execution evidence.
        self.probe = None
        self.expect_normalized = False
        self.name_guards_replaced = 0
        self.code_sha256 = code_fingerprint(data, self.copy_rule)
        self.duplicate_of = None
        previous = self._attempts.get(self.code_sha256) if self.code_sha256 else None
        try:
            proposed = OutputProbe.parse(data, self.task)
            self.expect_normalized = proposed.expect != data["expect"]
            command = proposed.command(self.task)
            _, self.name_guards_replaced = self.copy_rule.rewrite(proposed.expect)
        except ProbeValidationError as exc:
            self.retained = exc.accepted
            if "quote" not in self.retained:
                self.quote_lines = None
            self.issues = dict(exc.issues)
        else:
            # A runtime error or green base requires fresh code, not fresh evidence.
            self.retained = {
                "quote": proposed.quote,
                **{k: getattr(proposed, k) for k in DESCRIPTIONS},
            }
            self.issues = {}
            if not previous:
                self.probe = proposed
                return Action("bash", command=command)

        if previous:
            self.duplicate_of, reason = previous
            self.issues["duplicate_probe"] = (
                f"Same verification code as step {self.duplicate_of} ({reason}). "
                "Change the failing logic in setup, observe or expect. "
                "Whitespace, comments and rewritten descriptions do not fix it."
            )
        elif self.code_sha256 and self.issues.keys() - {"quote", "fields", *DESCRIPTIONS}:
            self._attempts[self.code_sha256] = (step, ", ".join(self.issues))
        raise ProbeValidationError(self.issues, self.retained)

    def observe(
        self,
        phase: str | None,
        before: str,
        after: str | None,
        obs: Observation,
        step: int,
    ) -> None:
        if before != after:
            self.checked_patch = ""
            self.outcome = "not_run"
            self.pending = bool(
                self.baseline_step and after and phase is None and production_patch(after)
            )
        if not phase or not self.probe:
            return
        self.pending = False
        stable = after is not None and before == after
        outcome = self.probe.outcome(obs, self.task) if stable else "not_run"
        if phase == "baseline":
            if not before and outcome == "failed":
                self.baseline_step = step
            elif stable and not before and self.code_sha256:
                self._attempts[self.code_sha256] = (step, _diagnostic(obs, outcome))
        elif self.baseline_step and production_patch(before):
            self.outcome = outcome
            self.checked_patch = _digest(before) if stable else ""
        self.evidence.append(
            {
                "phase": phase,
                "step": step,
                "outcome": outcome,
                "result_compared": f"CTXROUTE_{self.probe.fingerprint}:COMPARED"
                in obs.output.splitlines(),
                # outcome() already checked the final marker sequence.
                "copy_check": obs.output.rstrip().rsplit("\n", 3)[-3].rsplit(":", 1)[-1]
                if self.copy_rule.sizes and outcome != "not_run"
                else None,
                "probe_sha256": self.probe.fingerprint,
                "patch_sha256_before": _digest(before),
                "patch_sha256_after": _digest(after) if after is not None else None,
                "exit_code": obs.exit_code,
                "output_sha256": _digest(obs.output),
            }
        )

    def verified(self, patch: str) -> bool:
        return bool(
            self.baseline_step
            and production_patch(patch)
            and self.outcome == "passed"
            and self.checked_patch == _digest(patch)
        )

    def can_submit(self, progress: ProgressTracker) -> bool:
        return (
            self.verified(progress.patch)
            and not progress.reported_check_exit
            and all(check.outcome == "passed" for check in progress.checks)
        )

    def status(self) -> dict[str, Any]:
        return {
            "problem_sha256": _digest(self.task),
            "assertion_checkpoint": self.checkpoint.status(),
            **{key: self.retained.get(key, "") for key in ("quote", *DESCRIPTIONS)},
            "retained_fields": list(self.retained),
            "retained_code_preview": {
                field: self.retained[field][:500] for field in CODE_FIELDS if field in self.retained
            },
            "reused_fields": self.reused,
            "ignored_replacements": self.ignored_replacements,
            "quote_lines": self.quote_lines,
            "assertion_defects": list(self.issues),
            "code_sha256": self.code_sha256,
            "expect_normalized": self.expect_normalized,
            "copy_widths": list(self.copy_rule.sizes),
            "name_guards_replaced": self.name_guards_replaced,
            "duplicate_of_step": self.duplicate_of,
            "probe_sha256": self.probe.fingerprint if self.probe else "",
            "baseline_step": self.baseline_step,
            "current_result": self.outcome,
            "verified_patch_sha256": self.checked_patch if self.outcome == "passed" else "",
            "pending": self.pending,
        }

    def guidance(self, progress: ProgressTracker) -> tuple[str, str] | None:
        if not self.baseline_step:
            if progress.patch.strip():
                return "missing_baseline", (
                    "The base changed before verify_output. Undo only your own unverified edits "
                    "and establish the failing public example before repairing."
                )
            if self.issues:
                saved = ", ".join(self.retained) or "none"
                return "correct_output_assertion", (
                    "Correct all defects together in one verify_output action. "
                    f"Retained fields ({saved}) are reused automatically. Omit them unless "
                    "a code dependency also needs changing. "
                    f"Use {output_schema(self.retained)} with real inputs and functions. "
                    f"{OUTPUT_RULES} {describe_issues(self.issues)}"
                )
            return self.checkpoint.guidance(
                self.evidence[-1]["outcome"] if self.evidence else None, self.retained
            )
        if not production_patch(progress.patch):
            if progress.config.target_action_strategy:
                # Preserve the test-first policy's baseline and source-edit instructions.
                return None
            return "make_first_edit", (
                "The public output check failed on the base. Make a justified implementation "
                "change using the observed output. A test-only change cannot fix the issue. "
                "The same check will run automatically."
            )
        if self.pending:
            return "verify_output", "Run the frozen public output check on this diff."
        if self.outcome == "failed":
            return "repair_output", (
                "The final output still violates the original issue. Inspect the observed "
                "output and correct the implementation. Passing other tests cannot clear this."
            )
        if not self.verified(progress.patch):
            return "output_not_verified", (
                "The final output was not verified on this diff. Inspect execution errors "
                "and correct the implementation. Do not submit."
            )
        if not self.can_submit(progress):
            return "repair_regression", (
                "The output probe passed but an existing check failed or did not run. "
                "Resolve that check for the current diff before submitting."
            )
        return None
