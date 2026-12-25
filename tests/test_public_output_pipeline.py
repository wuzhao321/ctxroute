"""Exercise the final observable through a tiny public producer and its consumer."""

import difflib
import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from ctxroute.config import ArmConfig
from ctxroute.domain import ModelRequest, ModelResponse, Observation, Task
from ctxroute.models.scripted import ScriptedModel
from ctxroute.orchestrator.engine import Engine, RunResult
from ctxroute.orchestrator.task_output import OutputProbe
from ctxroute.sandbox.fake import FakeSandbox
from ctxroute.tracing.cost import Usage
from ctxroute.tracing.writer import RunWriter

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "configs/variants/A2-end-to-end.yaml"
ISSUE = Task(
    "fixture-only",
    "fixture/python",
    "initial",
    "ccode(cse('a[1]')) should assign the second element directly, without copying a.",
)
SPEC = {
    "defect": "Generated C makes an unnecessary copy of the input.",
    "expected_result": "The output must equal the second input element.",
    "quote": "assign the second element directly",
    "output": "C assignment reading the second input element without a copy",
    "setup": (
        "import re\n"
        "from emit import cse, ccode\n"
        "def reads_second(text):\n"
        "    access = re.fullmatch(r'out\\s*=\\s*(?:copy\\()?a\\[(\\d+)\\]\\)?;', text)\n"
        "    if not access: return False\n"
        "    i = int(access[1])\n"
        "    return i < 2 and all(a[i] == a[1] for a in ([3, 7], [9, -2]))"
    ),
    "observe": "ccode(cse('a[1]'))",
    "expect": "reads_second(actual) and 'copy' not in actual",
}
WRAPPED = dict(
    SPEC,
    setup=SPEC["setup"] + "\ndef produce(x): return ccode(cse(x))",
    observe="produce('a[1]')",
)
PROBE = json.dumps(dict(tool="verify_output", **SPEC))
SUBMIT = '{"tool":"submit"}'
ORIGINAL = (
    "def cse(expr): return 'copy(' + expr + ')'\n"
    "def ccode(expr): return 'out = ' + expr.replace('[1]', '[0]') + ';'\n"
)
# Correct IR. The published result still addresses the wrong element.
PARTIAL = ORIGINAL.replace("'copy(' + expr + ')'", "expr")
CORRECT = PARTIAL.replace(".replace('[1]', '[0]')", "")
TEST = "python -m pytest test_emit.py -q"
PRINT = "python - <<'PY'\nfrom emit import cse, ccode\nprint(ccode(cse('a[1]')))\nPY"


def bash(cmd: str) -> str:
    return json.dumps({"tool": "bash", "command": cmd})


class Example(FakeSandbox):
    """Use only literal fixture commands. Never run model text or user examples here."""

    def __init__(self, folder: Path):
        super().__init__()
        self.file = folder / "emit.py"
        self.file.write_text(ORIGINAL)
        (folder / "test_emit.py").write_text(
            "from emit import cse\ndef test_index(): assert cse('a[1]') == 'a[1]'\n"
        )
        self.checks = {OutputProbe(**spec).command() for spec in (SPEC, WRAPPED)}

    def execute(self, handle: str, command: str, timeout: float) -> Observation:
        assert handle in self.active
        self.commands.append(command)
        edits = {"partial": PARTIAL, "correct": CORRECT, "restore": ORIGINAL}
        if command in edits:
            self.file.write_text(edits[command])
            return Observation("edited", 0)
        if command == PRINT:
            args = ["-"]
            source = PRINT.split("\n", 1)[1].rsplit("\n", 1)[0]
        elif command in self.checks:
            args = ["-"]
            source = command.split("\n", 1)[1].rsplit("\n", 1)[0]
        elif command == TEST:
            args = ["-m", "pytest", "test_emit.py", "-q"]
            source = ""
        else:
            raise AssertionError(f"Unexpected fixture command {command!r}")
        proc = subprocess.run(
            [sys.executable, "-B", *args],
            text=True,
            input=source,
            cwd=self.file.parent,
            capture_output=True,
            timeout=timeout,
            env={"PATH": os.defpath, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
        )
        return Observation(proc.stdout + proc.stderr, proc.returncode)

    def patch(self, handle: str) -> str:
        assert handle in self.active
        return "".join(
            difflib.unified_diff(
                ORIGINAL.splitlines(True),
                self.file.read_text().splitlines(True),
                "a/emit.py",
                "b/emit.py",
            )
        )


def run(
    folder: Path, actions: list[str], issue: Task = ISSUE
) -> tuple[RunResult, list[dict[str, Any]], dict[str, Any]]:
    model = ScriptedModel(actions)
    sandbox = Example(folder)
    writer = RunWriter(folder, "fixture", {"kind": "unit_test_fixture_not_benchmark"})
    result = Engine(ArmConfig.load(CONFIG), model, sandbox, writer).run(issue, 1)
    assert sandbox.destroyed and not sandbox.active
    rows = [json.loads(s) for s in (writer.path / "traces.jsonl").read_text().splitlines()]
    state = json.loads((writer.path / "state.json").read_text())
    assert len([r for r in model.requests if r.purpose == "action"]) == len(actions)
    assert "verify_output" in model.requests[0].messages[0]["content"]
    return result, rows, state


def test_intermediate_module_green_but_wrong_generated_code_blocks_submit(tmp_path: Path) -> None:
    result, rows, state = run(tmp_path, [PROBE, bash("partial"), bash(TEST), SUBMIT])
    assert result.state.termination == "incomplete_validation"
    assert rows[-1]["error_type"] == "incomplete_validation" and not rows[-1]["executed"]
    assert state["verification"]["local_test_status"] == "passed"
    assert state["task_output"]["current_result"] == "failed"
    assert rows[-1]["progress"]["next_priority"] == "repair_output"
    assert not state["task_output"]["export_verified"]


def test_red_partial_green_same_check_with_new_diff(tmp_path: Path) -> None:
    result, rows, state = run(
        tmp_path, [PROBE, bash("partial"), bash("correct"), bash(TEST), SUBMIT]
    )
    assert result.state.termination == "submitted"
    checks = [r for r in rows if r.get("output_phase")]
    assert [r["output_phase"] for r in checks] == ["baseline", "current", "current"]
    assert [r["exit_code"] for r in checks] == [1, 1, 0]
    assert all(r["output_evidence"]["result_compared"] for r in checks)
    assert len({r["command"] for r in checks}) == 1
    assert all(r["origin"] == "automatic_verification" for r in checks[1:])
    assert checks[1]["patch_sha256_after"] != checks[2]["patch_sha256_after"]
    assert state["task_output"]["verified_patch_sha256"] == checks[2]["patch_sha256_after"]
    assert state["task_output"]["export_verified"]


def test_later_edit_revokes_passing_result(tmp_path: Path) -> None:
    result, rows, state = run(tmp_path, [PROBE, bash("correct"), bash("partial"), SUBMIT])
    assert [r["exit_code"] for r in rows if r.get("output_phase")] == [1, 0, 1]
    assert result.state.termination == "incomplete_validation"
    assert not state["task_output"]["export_verified"]


@pytest.mark.parametrize(
    "proposal",
    [
        {**SPEC, "quote": "a sentence absent from the issue"},
        {**SPEC, "observe": "cse('a[1]')"},
        {**SPEC, "expect": "True"},
    ],
)
def test_incomplete_or_unanchored_public_plan_never_executes(
    tmp_path: Path, proposal: dict[str, str]
) -> None:
    result, rows, _ = run(tmp_path, [json.dumps(dict(tool="verify_output", **proposal)), SUBMIT])
    assert rows[0]["error_type"] == "format_error" and not rows[0]["executed"]
    assert result.state.termination == "incomplete_validation"


class FeedbackAgent:
    """Fixed public fixture policy. Select actions only from the latest Engine feedback."""

    def complete(self, request: ModelRequest) -> ModelResponse:
        assert request.purpose == "action"
        message = request.messages[-1]["content"]
        next_action = json.loads(message.rsplit("\nNEXT ACTION ", 1)[1].split("\n", 1)[1])
        priority = next_action["priority"]
        if priority == "write_output_assertion":
            assert "out = copy(a[0]);" in message
            assert '"tool":"verify_output"' in next_action["guidance"]
        if priority == "repair_output":
            assert "Final output: 'out = a[0];'" in message
        action = {
            "identify_output": bash(PRINT),
            "write_output_assertion": PROBE,
            "make_first_edit": bash("partial"),
            "repair_output": bash("correct"),
            "verify_regressions": bash(TEST),
            "submit_decision": SUBMIT,
        }[priority]
        return ModelResponse(action, "local-feedback-fixture", Usage(0, 0, 0))


def test_feedback_drives_observation_assertion_repair_and_submit(tmp_path: Path) -> None:
    sandbox = Example(tmp_path)
    writer = RunWriter(tmp_path, "closed-loop", {"kind": "public_fixture"})
    result = Engine(ArmConfig.load(CONFIG), FeedbackAgent(), sandbox, writer).run(ISSUE, 1)
    rows = [json.loads(s) for s in (writer.path / "traces.jsonl").read_text().splitlines()]
    assert [r["progress"]["next_priority"] for r in rows] == [
        "identify_output",
        "write_output_assertion",
        "make_first_edit",
        "verify_output",
        "repair_output",
        "verify_output",
        "verify_regressions",
        "submit_decision",
    ]
    assert rows[0]["task_output"]["baseline_step"] is None
    assert rows[1]["task_output"]["baseline_step"] == 2
    assert rows[1]["task_output"]["assertion_checkpoint"]["reason"] == "printed_public_call"
    evidence = [r["output_evidence"] for r in rows if r.get("output_phase")]
    assert [e["outcome"] for e in evidence] == ["failed", "failed", "passed"]
    assert len({e["probe_sha256"] for e in evidence}) == 1
    assert rows[-2]["check_evidence"]["outcome"] == "passed"
    assert rows[-2]["patch_sha256_after"] == evidence[-1]["patch_sha256_after"]
    assert result.state.termination == "submitted" and result.patch
    assert json.loads((writer.path / "state.json").read_text())["task_output"]["export_verified"]
    assert result.state.accounted_cost == 0 and not sandbox.active


def test_automatic_probes_are_preserved_while_blocking_a_failed_edit_cycle(tmp_path: Path) -> None:
    result, rows, state = run(
        tmp_path,
        [PROBE]
        + [bash("partial"), bash("restore")] * 2
        + [bash("partial"), bash("correct"), bash(TEST), SUBMIT],
    )
    assert [row["step"] for row in rows if row.get("output_phase")] == [1, 3, 6, 10]
    assert rows[7]["progress"]["next_priority"] == "break_edit_cycle"
    assert rows[7]["edit_cycle_steps"] == [2, 4, 5, 7] and not rows[7]["executed"]
    assert rows[8]["executed"] and rows[8]["command"] == "correct"
    assert state["task_output"]["export_verified"] and result.state.termination == "submitted"


def test_one_corrected_proposal_can_drive_the_full_public_repair(tmp_path: Path) -> None:
    public = replace(
        ISSUE,
        problem_statement="ccode(cse('a[1]')) should\r\n" + SPEC["quote"] + "\nwithout copying a.",
    )
    incomplete = dict(
        SPEC,
        tool="verify_output",
        quote="return second",
        observe="cse('a[1]')",
        expect="not copies",
    )
    corrected = dict(SPEC, tool="verify_output", quote_lines=[2, 2])
    del corrected["quote"]
    actions = [
        json.dumps(incomplete),
        json.dumps(corrected),
        bash("partial"),
        bash("correct"),
        bash(TEST),
        SUBMIT,
    ]
    result, rows, state = run(tmp_path, actions, public)
    assert not rows[0]["executed"] and set(rows[0]["output_issues"]) == {
        "quote",
        "producer",
        "actual",
        "undefined",
        "result",
    }
    assert rows[1]["progress"]["next_priority"] == "correct_output_assertion"
    assert rows[1]["task_output"]["quote"] == SPEC["quote"]
    assert rows[1]["task_output"]["quote_lines"] == [2, 2]
    checks = [row["output_evidence"] for row in rows if "output_evidence" in row]
    assert [check["outcome"] for check in checks] == ["failed", "failed", "passed"]
    assert len({check["probe_sha256"] for check in checks}) == 1
    assert result.state.termination == "submitted" and state["task_output"]["export_verified"]
    assert result.state.accounted_cost == 0


def test_retained_fields_and_helper_drive_a_full_public_repair(tmp_path: Path) -> None:
    first = dict(WRAPPED, tool="verify_output", expect="assert reads_second(actual)")
    correction = dict(tool="verify_output", expect=WRAPPED["expect"])
    result, rows, state = run(
        tmp_path,
        [
            json.dumps(first),
            json.dumps(correction),
            bash("partial"),
            bash("correct"),
            bash(TEST),
            SUBMIT,
        ],
    )
    assert set(rows[0]["output_issues"]) == {"expect"} and not rows[0]["executed"]
    assert rows[1]["progress"]["next_priority"] == "correct_output_assertion"
    assert set(rows[1]["task_output"]["reused_fields"]) == set(WRAPPED) - {"expect"}
    frozen = state["task_output"]
    assert all(frozen[k] == WRAPPED[k] for k in ("quote", "output", "defect", "expected_result"))
    assert frozen["probe_sha256"] == OutputProbe(**WRAPPED).fingerprint
    assert [e["outcome"] for e in frozen["evidence"]] == ["failed", "failed", "passed"]
    assert all(e["probe_sha256"] == frozen["probe_sha256"] for e in frozen["evidence"])
    assert frozen["export_verified"] and result.state.termination == "submitted"


def test_preflight_correction_still_rechecks_each_source_edit(tmp_path: Path) -> None:
    bad = dict(
        WRAPPED,
        tool="verify_output",
        setup=WRAPPED["setup"] + "\ndef guard(text): return True",
        expect="guard(actual) and reads_second(actual) and unknown(actual)",
    )
    corrected = dict(tool="verify_output", setup=WRAPPED["setup"], expect=WRAPPED["expect"])
    result, rows, state = run(
        tmp_path,
        [
            json.dumps(bad),
            json.dumps(corrected),
            bash("partial"),
            bash("correct"),
            bash(TEST),
            SUBMIT,
        ],
    )
    assert not rows[0]["executed"]
    assert set(rows[0]["output_issues"]) == {"constant_check", "undefined"}
    assert set(rows[1]["task_output"]["reused_fields"]) == set(WRAPPED) - {"setup", "expect"}
    checks = state["task_output"]["evidence"]
    assert [e["outcome"] for e in checks] == ["failed", "failed", "passed"]
    assert len({e["probe_sha256"] for e in checks}) == 1
    assert state["task_output"]["export_verified"] and result.state.termination == "submitted"
