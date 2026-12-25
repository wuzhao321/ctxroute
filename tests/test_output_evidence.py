"""Evidence boundaries for an ordinary public API, with no task-specific fixtures."""

import hashlib
import json
import subprocess
import sys
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import pytest

from ctxroute.config import ArmConfig, ProgressConfig
from ctxroute.domain import Action, Observation, Task
from ctxroute.models.scripted import ScriptedModel
from ctxroute.orchestrator.engine import Engine, action_prompt
from ctxroute.orchestrator.progress import ProgressTracker
from ctxroute.orchestrator.task_output import OutputProbe, TaskOutput
from ctxroute.sandbox.fake import FakeSandbox
from ctxroute.tracing.writer import RunWriter

ROOT = Path(__file__).resolve().parents[1]
ISSUE = "Exporting one row via export(rows) should preserve the comma in a quoted field."
PROBE = OutputProbe(
    quote="preserve the comma in a quoted field",
    output="CSV with one row and two fields, preserving the comma",
    defect="An embedded comma splits a single quoted field.",
    expected_result="Parsing the exported row must recover both original fields.",
    setup="from report import export\nimport csv\nrows = [['a,b', 'c']]",
    observe="export(rows)",
    expect="list(csv.reader(actual.splitlines())) == rows",
)
VERIFY = json.dumps({"tool": "verify_output", **asdict(PROBE)})
PATCH = "diff --git a/report.py b/report.py\n+write_csv(rows)"
FAIL = Observation("CTXROUTE_" + PROBE.fingerprint + ":FAIL\n", 1)
PASS = Observation("CTXROUTE_" + PROBE.fingerprint + ":PASS\n", 0)


def test_default_arm_does_not_offer_the_new_action() -> None:
    assert "verify_output" not in action_prompt(ArmConfig.load(ROOT / "configs/arms/A2.yaml"))
    with pytest.raises(ValueError):
        ProgressConfig(task_output_verification=1)  # type: ignore[arg-type]


def test_negative_only_codegen_check_cannot_satisfy_expected_output() -> None:
    with pytest.raises(ValueError, match="positive property"):
        OutputProbe.parse(
            {**asdict(PROBE), "observe": "ccode(rows)", "expect": "'tmp' not in actual"},
            ISSUE + " See ccode(rows).",
        )


def test_empty_codegen_iteration_is_not_a_pass_even_if_all_would_be_true(tmp_path: Path) -> None:
    # This fixed fixture contains no calls to external programs or a task repository.
    spec = OutputProbe.parse(
        {
            "quote": "ccode(expr)",
            "output": "Emit an assignment for each input.",
            "defect": "Some assignments are missing.",
            "expected_result": "Each assignment should compute seven.",
            "setup": "def ccode(x): return str(x)\ndef evaluate(x): return int(x)\nitems = []",
            "observe": "[ccode(expr) for expr in items]",
            "expect": "all(evaluate(line) == 7 for line in actual)",
        },
        "ccode(expr) should emit assignments.",
    )
    code = spec.command().split("\n", 1)[1].rsplit("\n", 1)[0]
    proc = subprocess.run(
        [sys.executable, "-I", "-"],
        input=code,
        capture_output=True,
        text=True,
        cwd=tmp_path,
        timeout=5,
        check=False,
    )
    assert "No generated output" in proc.stderr
    assert spec.outcome(Observation(proc.stdout, proc.returncode)) == "not_run"


@pytest.mark.parametrize(
    "obs",
    [
        PASS,
        Observation("AssertionError: error during setup", 1),
        Observation(FAIL.output, 1, timed_out=True),
        Observation(FAIL.output, 1, output_limited=True),
        Observation(FAIL.output, 0),
        Observation(FAIL.output + "unexpected trailing output", 1),
    ],
)
def test_only_completed_negative_predicate_can_freeze_the_baseline(obs: Observation) -> None:
    check = TaskOutput(ISSUE)
    check.proposal(VERIFY, False)
    check.observe("baseline", "", "", obs, 1)
    assert check.baseline_step is None
    with pytest.raises(ValueError, match="Same verification code"):
        check.proposal(VERIFY, False, step=2)
    revised = VERIFY.replace("== rows", "== rows and bool(actual)")
    assert check.proposal(revised, False, step=3) is not None


def test_frozen_probe_cannot_be_replaced_or_pass_on_a_mutated_diff() -> None:
    check = TaskOutput(ISSUE)
    check.proposal(VERIFY, False)
    check.observe("baseline", "", "", FAIL, 1)
    with pytest.raises(ValueError, match="frozen"):
        check.proposal(VERIFY.replace("== rows", "!= []"), True)
    check.observe(None, "", PATCH, Observation("", 0), 2)
    assert check.pending
    check.observe("current", PATCH, PATCH + "\n+other", PASS, 3)
    assert not check.verified(PATCH) and not check.verified(PATCH + "\n+other")
    assert check.evidence[-1]["outcome"] == "not_run"


def test_output_check_without_implementation_change_cannot_submit() -> None:
    check = TaskOutput(ISSUE)
    check.proposal(VERIFY, False)
    check.observe("baseline", "", "", FAIL, 1)
    test_only = "diff --git a/tests/test_csv.py b/tests/test_csv.py\n+pass"
    check.observe(None, "", test_only, Observation("", 0), 2)
    check.observe("current", test_only, test_only, PASS, 3)
    assert not check.verified(test_only)


def test_checkpoint_waits_for_output_reproduction_before_counting_no_edit_commands() -> None:
    cfg = ProgressConfig(
        task_output_verification=True, first_edit_checkpoint=True, edit_prompt_after=2
    )
    tracker = ProgressTracker(cfg)
    tracker.observe("cat report.py", Observation("def export(rows): ...", 0), "")
    tracker.observe("python -c 'print(42)'", Observation("42", 0), "")
    assert tracker.edit_checkpoint_step is None
    tracker.observe(PROBE.command(), FAIL, "")
    tracker.confirm_output_baseline(3)
    assert tracker.edit_checkpoint_step == 3 and tracker.no_edit_commands == 0
    tracker.observe("cat report.py", Observation("def export(rows): ...", 0), "")
    assert tracker.no_edit_commands == 1


def test_output_pass_cannot_clear_a_separate_public_regression_failure() -> None:
    check = TaskOutput(ISSUE)
    check.proposal(VERIFY, False)
    check.observe("baseline", "", "", FAIL, 1)
    check.observe(None, "", PATCH, Observation("", 0), 2)
    check.observe("current", PATCH, PATCH, PASS, 3)
    tracker = ProgressTracker(ProgressConfig(task_output_verification=True))
    tracker.observe("edit", Observation("", 0), PATCH)
    tracker.observe("pytest tests/test_csv.py", Observation("1 failed", 1), PATCH)
    tracker.observe("pytest tests/test_other.py", Observation("1 passed", 0), PATCH)
    assert check.verified(PATCH) and not check.can_submit(tracker)
    tracker.observe("pytest tests/test_csv.py", Observation("1 passed", 0), PATCH)
    assert check.can_submit(tracker)


def test_export_drift_after_a_green_probe_is_not_a_successful_submission(tmp_path: Path) -> None:
    class DriftingSandbox(FakeSandbox):
        def patch(self, handle: str) -> str:
            if len(self.commands) < 2:
                return ""
            if len(self.commands) == 3 and self.patch_text:
                return PATCH + "\n+unverified"
            if len(self.commands) == 3:
                self.patch_text = PATCH
            return PATCH

        def execute(self, handle: str, command: str, timeout: float) -> Observation:
            super().execute(handle, command, timeout)
            if command == PROBE.command():
                return FAIL if len(self.commands) == 1 else PASS
            return Observation("edited", 0)

    cfg = ArmConfig.load(ROOT / "configs/variants/A2-end-to-end.yaml")
    writer = RunWriter(tmp_path, "drift", {"kind": "synthetic_test"})
    model = ScriptedModel([VERIFY, '{"tool":"bash","command":"edit"}', '{"tool":"submit"}'])
    result = Engine(cfg, model, DriftingSandbox(), writer).run(
        Task("csv-example", "local/reports", "base", ISSUE), 1
    )
    assert result.state.termination == "incomplete_validation"
    saved = json.loads((writer.path / "state.json").read_text())["task_output"]
    assert saved["current_result"] == "passed" and not saved["export_verified"]
    assert "output_export_mismatch" in (writer.path / "lifecycle.jsonl").read_text()


def scripted_checkpoint(
    directory: Path, actions: list[str], *, probe_result: Observation = FAIL
) -> tuple[FakeSandbox, ScriptedModel, list[dict[str, Any]], str | None]:
    cfg = ArmConfig.load(ROOT / "configs/variants/A2-end-to-end.yaml")
    sandbox = FakeSandbox({PROBE.command(): probe_result})
    model = ScriptedModel(actions)
    writer = RunWriter(directory, "csv", {"kind": "public_behavior_fixture"})
    result = Engine(cfg, model, sandbox, writer).run(Task("csv", "repo", "base", ISSUE), 1)
    rows = [json.loads(s) for s in (writer.path / "traces.jsonl").read_text().splitlines()]
    assert result.state.accounted_cost == 0 and not sandbox.active
    return sandbox, model, rows, result.state.termination


def bash(command: str) -> str:
    return json.dumps({"tool": "bash", "command": command})


DISPLAY = "python -c 'print(report.export(rows))'"
SUBMIT = '{"tool":"submit"}'


def test_discovery_blocks_prints_and_edits_but_leaves_one_specific_read(tmp_path: Path) -> None:
    read = "# question: Which delimiter is used?\ncat report.py"
    sandbox, model, rows, end = scripted_checkpoint(
        tmp_path, [bash(DISPLAY), bash(DISPLAY), bash(read), VERIFY, SUBMIT]
    )
    system = model.requests[0].messages[0]["content"]
    assert system.index('"tool":"verify_output"') < system.index('"tool":"bash"')
    assert rows[1]["progress"]["next_priority"] == "write_output_assertion"
    assert not rows[1]["executed"] and rows[1]["error_type"] == "output_assertion_required"
    assert rows[2]["task_output"]["assertion_checkpoint"]["inspection_step"] == 3
    assert "inspection was used" in rows[3]["progress"]["next_action"]
    assert sandbox.commands == [DISPLAY, read, PROBE.command()]
    assert rows[3]["task_output"]["baseline_step"] == 4
    assert rows[4]["progress"]["next_priority"] == "make_first_edit"
    assert end == "incomplete_validation"


def test_multiple_reads_and_disguised_edits_do_not_renew_inspection(tmp_path: Path) -> None:
    read = "# question: Which delimiter?\ncat report.py"
    edit = "# question: Change it?\necho changed > report.py"
    sandbox, _, rows, end = scripted_checkpoint(
        tmp_path, [bash(DISPLAY), bash(edit), bash(read), bash(read)]
    )
    assert end == "stagnation" and sandbox.commands == [DISPLAY, read]
    assert rows[-1]["task_output"]["assertion_checkpoint"]["blocked"] == 2
    assert rows[-1]["task_output"]["baseline_step"] is None


def test_one_recall_shares_the_inspection_allowance(tmp_path: Path) -> None:
    artifact = hashlib.sha256(b"synthetic output").hexdigest()
    recall = json.dumps({"tool": "recall", "id": artifact, "start": 0, "end": 3})
    sandbox, _, rows, _ = scripted_checkpoint(
        tmp_path, [bash(DISPLAY), recall, bash("# question: Why?\ncat report.py"), VERIFY, SUBMIT]
    )
    assert rows[1]["executed"] and rows[1]["exit_code"] == 0
    assert not rows[2]["executed"] and rows[2]["error_type"] == "output_assertion_required"
    assert sandbox.commands == [DISPLAY, PROBE.command()]


@pytest.mark.parametrize(
    ("commands", "reason"),
    [
        (["cat report.py"] * 2, "repeated_observation"),
        ([f"cat part{i}.py" for i in range(6)], "discovery_limit"),
    ],
)
def test_public_api_hints_are_optional_and_exploration_is_bounded(
    tmp_path: Path, commands: list[str], reason: str
) -> None:
    sandbox, _, rows, end = scripted_checkpoint(
        tmp_path, [*(bash(cmd) for cmd in commands), bash("new print"), bash("edit")]
    )
    assert rows[-3]["task_output"]["assertion_checkpoint"]["reason"] == reason
    assert rows[-2]["progress"]["next_priority"] == "write_output_assertion"
    assert end == "stagnation" and sandbox.commands == commands


@pytest.mark.parametrize(
    ("command", "obs"),
    [
        ("cat export.py", Observation("print(export(rows))", 0)),
        ("python -c 'print(1) # export(rows)'", Observation("1", 0)),
        ("python -c 'print(\"export(rows)\")'", Observation("export(rows)", 0)),
        ("python -c 'print(prepare(rows))'", Observation("prepared", 0)),
        (DISPLAY, Observation("", 0)),
        (DISPLAY, Observation("Traceback", 1)),
        (DISPLAY, Observation("partial", 0, timed_out=True)),
        (DISPLAY, Observation("partial", 0, output_limited=True)),
    ],
)
def test_unsuccessful_or_unrelated_observations_do_not_trigger_early(
    command: str, obs: Observation
) -> None:
    progress = ProgressTracker(ProgressConfig(task_output_verification=True))
    checkpoint = TaskOutput(ISSUE).checkpoint
    checkpoint.observe(Action("bash", command), obs, progress, 1)
    assert checkpoint.step is None


@pytest.mark.parametrize(
    ("obs", "cue"), [(PASS, "already passes"), (Observation("error", 1), "No valid")]
)
def test_failed_probe_setup_and_base_pass_have_bounded_correction(
    tmp_path: Path, obs: Observation, cue: str
) -> None:
    sandbox, _, rows, end = scripted_checkpoint(tmp_path, [VERIFY] * 3, probe_result=obs)
    assert rows[1]["progress"]["next_priority"] == "correct_output_assertion"
    assert cue in rows[1]["progress"]["next_action"]
    assert sandbox.commands == [PROBE.command()] and end == "format_failure"
    assert all(
        not r["executed"] and set(r["output_issues"]) == {"duplicate_probe"} for r in rows[1:]
    )
    assert all(r["task_output"]["duplicate_of_step"] == 1 for r in rows[1:])
    assert rows[-1]["task_output"]["baseline_step"] is None


def test_format_feedback_offers_probe_without_weakening_schema(tmp_path: Path) -> None:
    bad = VERIFY.replace(PROBE.expect, "True")
    sandbox, model, rows, end = scripted_checkpoint(tmp_path, [bash(DISPLAY), bad, VERIFY, SUBMIT])
    assert not rows[1]["executed"] and rows[1]["error_type"] == "format_error"
    message = model.requests[2].messages[1]["content"]
    assert "expect must check" in message and "Use {" in message and "verify_output" in message
    assert rows[2]["task_output"]["baseline_step"] == 3
    assert sandbox.commands == [DISPLAY, PROBE.command()] and end == "incomplete_validation"


def test_correction_can_replace_a_green_base_check_before_it_freezes(tmp_path: Path) -> None:
    weak = replace(PROBE, expect="actual.splitlines()[0][0] == 'a'")
    green = Observation("CTXROUTE_" + weak.fingerprint + ":PASS\n", 0)
    sandbox = FakeSandbox({weak.command(): green, PROBE.command(): FAIL})
    actions = [json.dumps({"tool": "verify_output", **asdict(weak)}), VERIFY, SUBMIT]
    model = ScriptedModel(actions)
    writer = RunWriter(tmp_path, "retry", {"kind": "public_behavior_fixture"})
    cfg = ArmConfig.load(ROOT / "configs/variants/A2-end-to-end.yaml")
    Engine(cfg, model, sandbox, writer).run(Task("csv", "repo", "base", ISSUE), 1)
    rows = [json.loads(s) for s in (writer.path / "traces.jsonl").read_text().splitlines()]
    assert rows[0]["task_output"]["baseline_step"] is None
    assert rows[1]["progress"]["next_priority"] == "correct_output_assertion"
    assert rows[1]["task_output"]["baseline_step"] == 2
    assert rows[1]["task_output"]["probe_sha256"] == PROBE.fingerprint
    assert rows[2]["progress"]["next_priority"] == "make_first_edit"


def test_target_policy_and_format_feedback_keep_the_required_action_visible(tmp_path: Path) -> None:
    cfg = ArmConfig.load(ROOT / "configs/variants/A2-end-to-end.yaml")
    cfg = replace(
        cfg,
        progress=replace(
            cfg.progress,
            regression_strategy=True,
            target_action_strategy=True,
            source_edit_strategy=True,
            failure_recovery_strategy=True,
        ),
    )
    model = ScriptedModel([bash(DISPLAY), VERIFY.replace(PROBE.expect, "True"), VERIFY, SUBMIT])
    sandbox = FakeSandbox({PROBE.command(): FAIL})
    writer = RunWriter(tmp_path, "recovery", {"kind": "public_behavior_fixture"})
    result = Engine(cfg, model, sandbox, writer).run(Task("csv", "repo", "base", ISSUE), 1)
    for req in model.requests[1:3]:
        last = req.messages[-1]["content"].rsplit("NEXT ACTION", 1)[-1]
        assert '"tool":"verify_output"' in last and '"tool": "submit"' not in last
    assert sandbox.commands == [DISPLAY, PROBE.command()]
    assert result.state.termination == "incomplete_validation"


def test_early_edits_must_be_reverted_before_a_baseline_is_allowed(tmp_path: Path) -> None:
    class PrematureEdit(FakeSandbox):
        def execute(self, handle: str, command: str, timeout: float) -> Observation:
            if command == "edit":
                self.patch_text = PATCH
            if command == "restore":
                self.patch_text = ""
            return super().execute(handle, command, timeout)

    cfg = ArmConfig.load(ROOT / "configs/variants/A2-end-to-end.yaml")
    sandbox = PrematureEdit({PROBE.command(): FAIL})
    model = ScriptedModel([bash("edit"), VERIFY, bash("restore"), VERIFY, SUBMIT])
    writer = RunWriter(tmp_path, "restore", {"kind": "public_behavior_fixture"})
    result = Engine(cfg, model, sandbox, writer).run(Task("csv", "repo", "base", ISSUE), 1)
    rows = [json.loads(s) for s in (writer.path / "traces.jsonl").read_text().splitlines()]
    assert rows[1]["progress"]["next_priority"] == "missing_baseline" and not rows[1]["executed"]
    assert rows[3]["task_output"]["baseline_step"] == 4
    assert result.state.termination == "incomplete_validation" and not result.patch


def test_malformed_json_is_distinct_from_a_rejected_output_assertion(tmp_path: Path) -> None:
    sandbox, _, rows, end = scripted_checkpoint(tmp_path, [VERIFY[:-1], VERIFY, SUBMIT])
    assert rows[0]["validation_kind"] == "action_format" and "output_issues" not in rows[0]
    assert not rows[0]["executed"] and rows[1]["task_output"]["baseline_step"] == 2
    assert sandbox.commands == [PROBE.command()] and end == "incomplete_validation"


def test_verified_draft_progress_allows_a_third_action(tmp_path: Path) -> None:
    # An empty draft followed by a nearly complete one used to exhaust both attempts.
    initial = {"tool": "verify_output"}
    middle = {**json.loads(VERIFY), "expect": "assert actual"}
    actions = [initial, middle, {**initial, "expect": PROBE.expect}]
    sandbox, _, rows, end = scripted_checkpoint(
        tmp_path, [*(json.dumps(x) for x in actions), SUBMIT]
    )
    assert end == "incomplete_validation" and rows[2]["task_output"]["baseline_step"] == 3
    rows = rows[:3]
    assert [r["format_failures"] for r in rows] == [1, 0, 0]
    assert [r["correction_progress"] for r in rows] == [False, True, True]
    assert set(rows[1]["output_issues"]) == {"expect"}
    assert set(rows[2]["task_output"]["reused_fields"]) == set(asdict(PROBE)) - {"expect"}
    assert sandbox.commands == [PROBE.command()]


@pytest.mark.parametrize(
    "next_draft",
    [
        '{"tool":"verify_output","expect":"assert  actual"}',
        '{"tool":"verify_output","setup":"if"}',
        "invalid JSON",
    ],
)
def test_stalled_or_regressing_drafts_cannot_reclaim_progress(
    tmp_path: Path, next_draft: str
) -> None:
    bad = json.dumps({**json.loads(VERIFY), "expect": "assert actual"})
    actions = ['{"tool":"verify_output"}', bad, next_draft, bad, VERIFY]
    sandbox, model, rows, end = scripted_checkpoint(tmp_path, actions)
    assert [r["format_failures"] for r in rows] == [1, 0, 1, 2]
    assert [r["correction_progress"] for r in rows] == [False, True, False, False]
    assert not sandbox.commands and end == "format_failure" and len(model.requests) == 4
