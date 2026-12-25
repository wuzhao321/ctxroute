"""Public-only check validation. Only the fixed local examples below run as Python."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from ctxroute.config import ArmConfig
from ctxroute.domain import Observation, Task
from ctxroute.models.scripted import ScriptedModel
from ctxroute.orchestrator.engine import Engine
from ctxroute.orchestrator.output_validation import ProbeValidationError, numbered_issue
from ctxroute.orchestrator.task_output import OutputProbe, TaskOutput
from ctxroute.sandbox.fake import FakeSandbox
from ctxroute.tracing.writer import RunWriter

ROOT = Path(__file__).resolve().parents[1]
ISSUE = "Call ccode(x).\r\n\rThe `output` must be correct.\n  Preserve spacing.\r\n"
EXCERPT = "The `output` must be correct.\n  Preserve spacing."
SPEC = {
    "defect": "The generated assignment copies a temporary instead of doubling x.",
    "expected_result": "The numeric output equals twice the input.",
    "output": "The emitted assignment sets the output to the public input doubled.",
    "setup": (
        "def ccode(x): return 'out = ' + str(2*x)\n"
        "def compute(text): return int(text.split('=')[1])\n"
        "x = 4\nexpected = 8"
    ),
    "observe": "ccode(x)",
    "expect": "'copy' not in actual and compute(actual) == expected",
}


def test_text_and_line_selectors_agree_without_changing_problem_hash() -> None:
    assert numbered_issue(ISSUE) == (
        "L1 | Call ccode(x).\nL2 | \nL3 | The `output` must be correct.\nL4 |   Preserve spacing."
    )
    selected = OutputProbe.parse(dict(SPEC, quote_lines=[3, 4]), ISSUE)
    assert selected.quote == EXCERPT
    for newline in ("\n", "\r", "\r\n"):
        spec = dict(SPEC, quote=EXCERPT.replace("\n", newline))
        assert OutputProbe.parse(spec, ISSUE).fingerprint == selected.fingerprint
    check = TaskOutput(ISSUE)
    check.proposal(json.dumps(dict(SPEC, tool="verify_output", quote_lines=[1, 3])), False)
    status = check.status()
    assert status["problem_sha256"] == hashlib.sha256(ISSUE.encode()).hexdigest()
    assert status["quote_lines"] == [1, 3]
    assert status["quote"] == "Call ccode(x).\n\nThe `output` must be correct."


@pytest.mark.parametrize(
    "source",
    [
        {},
        {"quote": ""},
        {"quote": 123},
        {"quote": "The output must be correct."},
        {"quote": EXCERPT.replace("  ", " ")},
        {"quote": "L3 | The `output`"},
        {"quote": EXCERPT, "quote_lines": [3, 4]},
        *(
            {"quote_lines": span}
            for span in (
                1,
                "3-4",
                [],
                [3],
                [1, 2, 3],
                [0, 1],
                [2, 2],
                [4, 3],
                [4, 5],
                [True, 1],
                [1, 2.0],
                ["3", 4],
            )
        ),
    ],
)
def test_invalid_evidence_cannot_select_or_invent_issue_text(source: dict[str, Any]) -> None:
    with pytest.raises(ProbeValidationError) as error:
        OutputProbe.parse({**SPEC, **source}, ISSUE)
    assert set(error.value.issues) == {"quote"}


def test_schema_and_syntax_errors_are_independent() -> None:
    malformed = dict(quote=None, output="", setup="if", observe=")", expect="(", extra="x")
    with pytest.raises(ProbeValidationError) as error:
        OutputProbe.parse(malformed, ISSUE)
    assert set(error.value.issues) == {
        "fields",
        "quote",
        "output",
        "defect",
        "expected_result",
        "setup",
        "observe",
        "expect",
    }


def test_feedback_in_next_request_and_successful_correction(tmp_path: Path) -> None:
    invalid = dict(
        SPEC,
        tool="verify_output",
        quote="The output must be correct.",
        observe="[(name, expr) for name, expr in substitutions]",
        expect="not any(substitutions)",
    )
    corrected = dict(SPEC, tool="verify_output", quote_lines=[3, 3])
    model = ScriptedModel([json.dumps(invalid), json.dumps(corrected), '{"tool":"submit"}'])
    cfg = ArmConfig.load(ROOT / "configs/variants/A2-end-to-end.yaml")
    spec = OutputProbe.parse(dict(SPEC, quote_lines=[3, 3]), ISSUE)
    sandbox = FakeSandbox(
        {
            spec.command(): Observation(
                f"CTXROUTE_{spec.fingerprint}:COMPARED\nCTXROUTE_{spec.fingerprint}:FAIL", 1
            )
        }
    )
    writer = RunWriter(tmp_path, "issue", {"kind": "synthetic_test"})
    result = Engine(cfg, model, sandbox, writer).run(Task("fixture", "demo", "base", ISSUE), 1)
    traces = [json.loads(s) for s in (writer.path / "traces.jsonl").read_text().splitlines()]
    assert result.state.accounted_cost == 0 and sandbox.commands == [spec.command()]
    assert numbered_issue(ISSUE) in model.requests[0].messages[-1]["content"]
    assert not traces[0]["executed"] and not traces[0]["task_output"]["baseline_step"]
    assert traces[0]["validation_kind"] == "output_assertion"
    defects = traces[0]["output_issues"]
    assert set(defects) == {"quote", "producer", "actual", "result", "undefined"}
    assert '"quote_lines":[3,3]' in defects["quote"]
    assert "ccode" in defects["producer"] and "computed values" in defects["result"]
    content = model.requests[1].messages[-1]["content"]
    advice = json.loads(content.rsplit("\nNEXT ACTION ", 1)[1].split("\n", 1)[1])
    assert advice["priority"] == "correct_output_assertion"
    assert all(message in advice["guidance"] for message in defects.values())
    assert traces[1]["task_output"]["assertion_defects"] == []
    assert traces[1]["task_output"]["baseline_step"] == 2
    assert traces[2]["progress"]["next_priority"] == "make_first_edit"


@pytest.mark.parametrize(
    "expect",
    [
        "bool(actual)",
        "actual == actual",
        "len(actual) == 7",
        "'=' in actual",
        "'tmp' not in actual",
        "actual == 'out = 8'",
        "True or compute(actual) == expected",
        "all('=' in line for line in actual)",
        "bool(actual) and expected == 8",
        "compute(actual) == compute(actual)",
        "unknown(actual)",
    ],
)
def test_generated_code_needs_a_positive_computation(expect: str) -> None:
    with pytest.raises(ProbeValidationError) as error:
        OutputProbe.parse(dict(SPEC, quote_lines=[3, 3], expect=expect), ISSUE)
    expected = {"result"}
    if expect in ("actual == actual", "True or compute(actual) == expected"):
        expected.add("constant_check")
    if expect == "unknown(actual)":
        expected.add("undefined")
    assert set(error.value.issues) == expected


def test_using_an_unrelated_function_or_shadowing_actual_is_rejected() -> None:
    with pytest.raises(ProbeValidationError) as error:
        OutputProbe.parse(
            dict(
                SPEC, quote_lines=[1, 1], observe="list(x)", expect="all(actual==8 for actual in x)"
            ),
            "Call export(x) to get the result.",
        )
    assert {"producer", "actual"} <= error.value.issues.keys()


@pytest.mark.parametrize(
    ("observe", "expect", "outcome"),
    [
        ("ccode(x) if False else str(x)", "compute(actual) == expected", "not_run"),
        ("ccode(x)", "False and compute(actual) == expected", "not_run"),
        ("ccode(x)", "bool(actual) and all(compute(actual) == v for v in [])", "not_run"),
        ("ccode(x)", "all(compute(actual) == v for v in [8])", "passed"),
        ("ccode(x)", "compute(actual) == expected + 1", "failed"),
        ("ccode(x)", "compute(actual) == expected", "passed"),
    ],
)
def test_execution_requires_the_call_and_actual_read(
    tmp_path: Path, observe: str, expect: str, outcome: str
) -> None:
    spec = OutputProbe.parse(dict(SPEC, quote_lines=[3, 3], observe=observe, expect=expect), ISSUE)
    program = spec.command(ISSUE).split("\n", 1)[1].rsplit("\n", 1)[0]
    proc = subprocess.run(
        [sys.executable, "-I", "-"],
        cwd=tmp_path,
        input=program,
        text=True,
        capture_output=True,
        timeout=5,
        check=False,
    )
    assert spec.outcome(Observation(proc.stdout + proc.stderr, proc.returncode)) == outcome
    if outcome == "not_run":
        assert any(
            text in proc.stderr
            for text in ("did not execute", "did not read", "No result comparison")
        )
