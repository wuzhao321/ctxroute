"""Only repeated failed edit transitions should intervene in the next identical edit."""

import json
from dataclasses import replace
from pathlib import Path

import pytest

from ctxroute.config import ArmConfig, ProgressConfig
from ctxroute.domain import Action, Observation, Task
from ctxroute.models.scripted import ScriptedModel
from ctxroute.orchestrator.engine import Engine
from ctxroute.orchestrator.progress import ProgressTracker
from ctxroute.sandbox.fake import FakeSandbox
from ctxroute.tracing.writer import RunWriter

CONFIG = Path(__file__).resolve().parents[1] / "configs/arms/A2.yaml"
EDIT = "apply candidate"
UNDO = "undo candidate"
PATCH = "diff --git a/example.py b/example.py\n+invalid"
FAILED = Observation("import failed", 1)
RESTORED = Observation("restored", 0)


def test_edit_cycles_are_opt_in() -> None:
    with pytest.raises(ValueError, match="cycle"):
        ProgressConfig(detect_edit_cycles=1)  # type: ignore[arg-type]
    tracker = ProgressTracker(ArmConfig.load(CONFIG).progress)
    for _ in range(3):
        tracker.observe(EDIT, FAILED, PATCH)
        tracker.observe(UNDO, RESTORED, "")
        assert not tracker.blocks(Action("bash", EDIT))


@pytest.mark.parametrize(
    ("command", "obs", "patch"),
    [
        ("new correction", FAILED, PATCH),
        (EDIT, Observation("different evidence", 1), PATCH),
        (EDIT, Observation(FAILED.output, 2), PATCH),
        (EDIT, FAILED, PATCH + "\n+more"),
    ],
)
def test_new_transition_is_allowed(command: str, obs: Observation, patch: str) -> None:
    tracker = ProgressTracker(ProgressConfig(detect_edit_cycles=True))
    tracker.observe(EDIT, FAILED, PATCH)
    tracker.observe(UNDO, RESTORED, "")
    tracker.observe(command, obs, patch)
    tracker.observe(UNDO, RESTORED, "")
    assert not tracker.cycle_steps and not tracker.blocks(Action("bash", EDIT))


@pytest.mark.parametrize(
    ("start", "patch", "first"),
    [("previous", PATCH, FAILED), ("", "", FAILED), ("", PATCH, RESTORED)],
)
def test_different_start_unchanged_patch_or_success_does_not_trigger(
    start: str, patch: str, first: Observation
) -> None:
    tracker = ProgressTracker(ProgressConfig(detect_edit_cycles=True))
    tracker.patch = start
    for _ in range(2):
        tracker.observe(EDIT, first, patch)
        tracker.observe(UNDO, RESTORED, "")
    assert not tracker.cycle_steps and not tracker.blocks(Action("bash", EDIT))


class AlternatingSandbox(FakeSandbox):
    def execute(self, handle: str, command: str, timeout: float) -> Observation:
        super().execute(handle, command, timeout)
        if command == EDIT:
            self.patch_text = PATCH
            return FAILED
        if command == UNDO:
            self.patch_text = ""
            return RESTORED
        return Observation("inspected", 0)


@pytest.mark.parametrize("recover", [False, True])
def test_engine_blocks_next_cycle_but_accepts_a_new_hypothesis(
    tmp_path: Path, recover: bool
) -> None:
    cfg = ArmConfig.load(CONFIG)
    cfg = replace(cfg, progress=replace(cfg.progress, detect_edit_cycles=True))
    commands = [EDIT, UNDO] * 2 + [EDIT]
    commands += ["cat example.py", EDIT] if recover else [EDIT]
    actions = [json.dumps({"tool": "bash", "command": cmd}) for cmd in commands]
    if recover:
        actions.append('{"tool":"submit"}')
    model, sandbox = ScriptedModel(actions), AlternatingSandbox()
    writer = RunWriter(tmp_path, "cycle", {"kind": "local_fixture"})
    result = Engine(cfg, model, sandbox, writer).run(Task("case", "repo", "base", "Fix it"), 1)
    rows = [json.loads(s) for s in (writer.path / "traces.jsonl").read_text().splitlines()]
    assert rows[4]["progress"]["next_priority"] == "break_edit_cycle"
    assert rows[4]["edit_cycle_steps"] == [1, 2, 3, 4]
    assert not rows[4]["executed"] and rows[4]["error_type"] == "repeated_action_blocked"
    assert "NOT executed" in rows[5]["progress"]["next_action"]
    if recover:
        assert sandbox.commands == [EDIT, UNDO] * 2 + ["cat example.py", EDIT]
        assert "edit_cycle_steps" not in rows[6]["progress"]
        assert rows[6]["executed"] and rows[6]["exit_code"] == 1
    else:
        assert sandbox.commands == [EDIT, UNDO] * 2
        assert result.state.termination == "stagnation" and not result.patch
    assert not sandbox.active and result.state.accounted_cost == 0


def test_changed_automatic_observation_is_new_evidence() -> None:
    tracker = ProgressTracker(ProgressConfig(detect_edit_cycles=True))
    for output in ["wrong number", "wrong shape"]:
        tracker.observe(EDIT, FAILED, PATCH)
        tracker.observe("check", Observation(output, 1), PATCH, automatic=True)
        tracker.observe(UNDO, RESTORED, "")
    assert not tracker.cycle_steps and not tracker.blocks(Action("bash", EDIT))
