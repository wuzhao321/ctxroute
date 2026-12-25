"""Bound the transition from inspecting public behavior to writing an assertion."""

import ast
import json
import re
import shlex
from collections.abc import Collection

from ctxroute.domain import Action, Observation
from ctxroute.orchestrator.progress import ProgressTracker
from ctxroute.router.rules import classify

DESCRIPTIONS = {
    "output": "final user-visible artifact or value",
    "defect": "specific observed behavior to eliminate",
    "expected_result": "independent calculation or value that must remain correct",
}
CODE_FIELDS = ("setup", "observe", "expect")


def output_schema(retained: Collection[str] = ()) -> str:
    """On correction, ask only for missing or rejected parts of the proposal."""
    fields: dict[str, object] = {"tool": "verify_output"}
    if "quote" not in retained:
        fields["quote_lines"] = [1, 1]
    fields.update(
        {
            key: value
            for key, value in {
                **DESCRIPTIONS,
                "setup": "imports, inputs, reference calculation and helper definitions",
                "observe": "one expression calling the final API or your setup helper",
                "expect": "one Boolean expression checking the defect and result of actual",
            }.items()
            if key not in retained
        }
    )
    return json.dumps(fields, separators=(",", ":"))


OUTPUT_SCHEMA = output_schema()
QUOTE_HELP = (
    'Choose relevant "quote_lines":[start,end] with 1-based inclusive issue lines (repeat '
    'the number for one line), or replace it with "quote" containing a short exact excerpt '
    "without the line labels."
)
OUTPUT_RULES = (
    "State the defect to eliminate and the independent expected_result to preserve. "
    "Treat reported bad output as evidence of the defect. Never use it as expected. "
    "setup contains Python statements defining inputs, the reference and helpers. "
    "observe is ONE expression calling the final API directly or through a helper defined "
    "in setup. The runner sets actual = (observe). expect is ONE Boolean expression using "
    "actual to reject the defect and verify the result. Put imports, def, loops and assignments "
    "in setup. Define every name you use. Avoid constant checks and placeholder functions. "
    "Use the issue's explicit complaint to check the repair goal. An expected result must "
    "still hold after removing the defect. Compare final values, not intermediate variables. "
    "Write consume(actual) == expected directly in expect, with your own setup helper. "
    "No assignments, semicolons or assert statements. For redundant copies check data "
    "movement across all indices. Temporary names may change or be reused."
)
EMITTER = re.compile(r"\b(ccode|fcode|cxxcode|codegen)\s*\(")


def output_functions(task: str) -> set[str]:
    """Prefer explicit emitters. With ambiguous APIs leave discovery to the agent."""
    if emitters := set(EMITTER.findall(task)):
        return emitters
    names = set(re.findall(r"\b([A-Za-z_]\w*)\(", task)) - {"print", "pprint"}
    return names if len(names) == 1 else set()


def _printed_call(command: str, producers: set[str]) -> bool:
    """Syntactic hint only. Never execute the command or grant verification credit."""
    if not producers:
        return False
    try:
        match = re.fullmatch(
            r"python(?:3)?\s+(?:-\s+)?<<\s*(['\"]?)(\w+)\1[ \t]*\n(.*)\n\2",
            command.strip(),
            re.DOTALL,
        )
        if match:
            source = match[3]
        else:
            words = shlex.split(command)
            if len(words) != 3 or words[:2] not in (["python", "-c"], ["python3", "-c"]):
                return False
            source = words[2]
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return False
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in {"print", "pprint"}
        ):
            for call in ast.walk(node):
                if isinstance(call, ast.Call):
                    func = call.func
                    if isinstance(func, ast.Name) and func.id in producers:
                        return True
                    if isinstance(func, ast.Attribute) and func.attr in producers:
                        return True
    return False


class AssertionCheckpoint:
    def __init__(self, task: str) -> None:
        self.emitters = set(EMITTER.findall(task))
        self.producers = self.emitters or set(re.findall(r"\b([A-Za-z_]\w*)\s*\(", task))
        self.producers = self.producers.difference({"print", "pprint"})
        self.step: int | None = None
        self.reason = ""
        self.inspection_step: int | None = None
        self.blocked = 0

    def request(self, step: int, reason: str) -> None:
        if self.step is None:
            self.step, self.reason = step, reason

    def observe(
        self, action: Action, obs: Observation | None, progress: ProgressTracker, step: int
    ) -> None:
        if self.step is not None:
            return
        if (
            obs is not None
            and obs.exit_code == 0
            and not obs.timed_out
            and not obs.output_limited
            and obs.output.strip()
            and not progress.patch
            and _printed_call(action.command, self.producers)
        ):
            self.request(step, "printed_public_call")
        elif progress.unchanged_repeats >= progress.config.repeat_warn_after:
            self.request(step, "repeated_observation")
        elif step >= progress.config.edit_prompt_after:
            self.request(step, "discovery_limit")

    def blocks(self, action: Action, step: int) -> bool:
        """Allow one source read for an explicit gap or one artifact recall."""
        if self.step is None:
            return False
        question, _, read = action.command.partition("\n")
        if self.inspection_step is None and (
            action.kind == "recall"
            or (re.fullmatch(r"# question:\s*\S.*", question) and classify(read) == "read")
        ):
            self.inspection_step = step
            return False
        self.blocked += 1
        return True

    def guidance(self, outcome: str | None, retained: Collection[str] = ()) -> tuple[str, str]:
        producer = ""
        if self.emitters:
            producer = (
                " In observe call "
                + " or ".join(sorted(self.emitters))
                + " directly or via a setup helper to emit the final assignments. "
                "In expect parse the emitted layout, including indexed assignments, on "
                "both buggy and repaired outputs. Compare the complete numeric values on "
                "concrete inputs with an independent reference BEFORE checking the defect. "
                "A skipped comparison cannot establish failure. Intermediate substitutions "
                "alone are insufficient."
            )
        if self.step is None:
            return "identify_output", (
                "Identify the final output in the public issue. Inspect only what you need "
                "to reproduce it, then send verify_output before editing. "
                "Separate the reported defect from the calculation to preserve." + producer
            )
        reason = {
            "printed_public_call": f"Step {self.step} printed a candidate output.",
            "repeated_observation": "The last observation was repeated without progress.",
            "discovery_limit": "The initial investigation allowance is used.",
            "probe": "Complete the public output check.",
        }[self.reason]
        if outcome == "passed":
            reason = "This check already passes on the base. Reproduce the reported defect."
        elif outcome == "not_run":
            reason = "No valid predicate result. Correct setup, observation or predicate errors."
        citation = "Keep the retained issue evidence." if "quote" in retained else QUOTE_HELP
        tip = (
            f"{reason} Send {output_schema(retained)} now. {citation} Reuse the public input. "
            f"{OUTPUT_RULES}"
            + producer
            + " Printing again cannot establish the baseline. Omit remember."
        )
        if self.inspection_step is None:
            tip += (
                " Only if essential evidence is missing, one inspection is available. "
                "Use a bash comment '# question: <gap>' on its own line followed by a "
                "single source read, or recall one available artifact if enabled."
            )
        else:
            tip += " The inspection was used. Only verify_output can advance this stage."
        return "correct_output_assertion" if outcome else "write_output_assertion", tip

    def status(self) -> dict[str, str | int | None]:
        return {
            "step": self.step,
            "reason": self.reason,
            "inspection_step": self.inspection_step,
            "blocked": self.blocked,
        }
