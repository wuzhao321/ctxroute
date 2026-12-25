"""Read-only search equivalence must not suppress edits, tests or changed inputs."""

import json
from pathlib import Path

import pytest

from ctxroute.config import ArmConfig, ProgressConfig
from ctxroute.domain import Action, Observation, Task
from ctxroute.models.scripted import ScriptedModel
from ctxroute.orchestrator.engine import Engine
from ctxroute.orchestrator.progress import ProgressTracker
from ctxroute.orchestrator.source_search import source_search
from ctxroute.sandbox.fake import FakeSandbox
from ctxroute.tracing.writer import RunWriter

ROOT = Path(__file__).resolve().parents[1]
SEARCH = """python - <<'PY'
import re
p='module.py'
s=open(p).read()
# find definitions
for i, line in enumerate(s.splitlines(), 1):
    if 'render' in line:
        print(i, line)
PY"""
SAME = (
    SEARCH.replace("# find definitions", "# check again\n")
    .replace("p='module.py'", 'p = "module.py"')
    .replace("PY", "CODE")
)


def test_comment_changes_and_interleaved_searches_cannot_reset_the_history() -> None:
    progress = ProgressTracker(ProgressConfig())
    assert source_search(SEARCH) == source_search(SAME)
    progress.observe(SEARCH, Observation("", 0), "", step=8)
    progress.observe("rg -n title package", Observation("file:12", 0), "", step=9)
    assert progress.blocks(Action("bash", command=SAME))
    assert progress.duplicate_search and progress.duplicate_search.step == 8
    assert "empty output" in progress.repeat_feedback()
    assert progress.executed_commands == 2 and not progress.first_edit_step
    for old, new in (
        ("python -", "python3 -"),
        ("module.py", "other.py"),
        ("render", "new_function"),
    ):
        command = SEARCH.replace(old, new)
        assert not progress.blocks(Action("bash", command=command))


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("rg -n 'word|pattern' src", 'rg   -n   "word|pattern"  src # look again'),
        ("git grep 'render' lib", "git grep render lib"),
        ("grep -R -n 'class Example' src", 'grep -R   -n "class Example" src'),
        (
            "python -c 'print(open(\"app.py\").read())'",
            "python - <<'END'\n# note\nprint(open('app.py').read())\nEND",
        ),
        (
            "python -c 'from pathlib import Path; print(Path(\"a.py\").read_text())'",
            "python - <<'PY'\nfrom pathlib import Path\nprint(Path('a.py').read_text())\nPY",
        ),
    ],
)
def test_equivalent_searches_reuse_evidence_until_an_edit(before: str, after: str) -> None:
    tracker = ProgressTracker(ProgressConfig())
    tracker.observe(before, Observation("found", 0), "", step=1)
    assert tracker.blocks(Action("bash", command=after))
    assert not tracker.blocks(Action("bash", command=after), automatic=True)
    tracker.observe("change", Observation("", 0), "+new input", step=3)
    assert not tracker.blocks(Action("bash", command=after))
    tracker.observe("restore", Observation("", 0), "", step=4)
    assert not tracker.blocks(Action("bash", command=before))


def test_no_match_is_evidence_and_different_query_is_permitted() -> None:
    tracker = ProgressTracker(ProgressConfig())
    tracker.observe("rg foo src", Observation("", 1), "")
    assert tracker.blocks(Action("bash", command="rg 'foo' src"))
    for cmd in ["rg bar src", "rg foo library", "rg -i foo src", "grep foo src"]:
        assert not tracker.blocks(Action("bash", command=cmd))
    tracker.observe("build", Observation("", 0), "")
    assert not tracker.blocks(Action("bash", command="rg foo src"))


@pytest.mark.parametrize(
    "obs",
    [
        Observation("", 124, timed_out=True),
        Observation("", 0, output_limited=True),
        Observation("error", 2),
    ],
)
def test_failed_or_incomplete_search_is_not_cached(obs: Observation) -> None:
    tracker = ProgressTracker(ProgressConfig())
    tracker.observe("grep 'name' a.py", obs, "")
    assert not tracker.blocks(Action("bash", command="grep name a.py"))


@pytest.mark.parametrize(
    "command",
    [
        "python -m pytest test_file.py",
        "python - <<'PY'\nprint(open('x.py','w'))\nPY",
        "python - <<'PY'\nprint(open('x.py',mode='a'))\nPY",
        "python - <<'PY'\nprint(open('x.py').read())\nopen('x.py','w').write('change')\nPY",
        "python - <<'END'\nimport os\nprint(open('x.py').read())\nos.unlink('x.py')\nEND",
        "python - <<'PY'\nprint(open('x.py').read())\nPY\necho other",
        "python -c 'print(1)'",
        "python -c 'print(open(\"x.py\").read())' && echo y",
        "rg --pre=process expression file.py",
        "rg foo file.py > saved",
        "rg foo file.py && sed -i 's/a/b/g' file.py",
        "rg foo *.py",
        "rg $pattern src",
        "sed -i 's/a/b/' file.py",
    ],
)
def test_unknown_or_mutating_commands_keep_the_ordinary_repeat_policy(command: str) -> None:
    assert source_search(command) is None


def test_source_views_respect_the_configured_repeat_threshold() -> None:
    tracker = ProgressTracker(ProgressConfig())
    for cmd in ("sed -n '1,2p' module.py", 'sed -n "1,2p" module.py', "sed  -n 1,2p module.py"):
        assert not tracker.blocks(Action("bash", command=cmd))
        tracker.observe(cmd, Observation("lines", 0), "")
    assert tracker.blocks(Action("bash", command="sed -n 1,2p module.py"))
    assert not tracker.blocks(Action("bash", command="sed -n 3,4p module.py"))


def test_engine_reports_the_original_search_and_blocks_before_dispatch(tmp_path: Path) -> None:
    sandbox = FakeSandbox({SEARCH: Observation("", 0)})
    commands = [SEARCH, SAME, "rg render other.py", SAME, SEARCH]
    model = ScriptedModel([json.dumps({"tool": "bash", "command": s}) for s in commands])
    writer = RunWriter(tmp_path, "search", {"kind": "fixture"})
    cfg = ArmConfig.load(ROOT / "configs/arms/A1.yaml")
    run = Engine(cfg, model, sandbox, writer).run(
        Task("demo", "repo", "base", "repair a public function"), 1
    )
    events = [json.loads(s) for s in (writer.path / "traces.jsonl").read_text().splitlines()]
    assert sandbox.commands == [SEARCH, commands[2]]
    assert events[1]["duplicate_search_of_step"] == events[-1]["duplicate_search_of_step"] == 1
    assert events[0]["search_sha256"] == events[1]["search_sha256"]
    assert not events[1]["executed"] and "artifact_id" not in events[1]
    assert "Same source search as step 1" in model.requests[2].messages[-1]["content"]
    assert run.state.termination == "stagnation" and not sandbox.active
