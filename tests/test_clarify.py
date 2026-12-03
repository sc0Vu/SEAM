"""Clarify before planning (seam_merge/coordinator/clarify.py, doc §15.1): open
decisions are validated, answered in a file, and reach the planner as settled, with
defaults marked as defaults. No model calls: the clarifier runs on a fake sandbox."""

import json
import shlex

import pytest

from seam_merge import cli
from seam_merge.coordinator.clarify import (
    MAX_DECISIONS,
    Clarification,
    Clarifier,
    ClarifyError,
    ClarifyFailed,
    clarification_from_dict,
    decided_goal,
    decision_from_dict,
    decisions_record,
    decisions_to_json,
    load_decisions,
)
from seam_merge.planners.claude_code import (
    CLARIFY_SCHEMA,
    PLANNER_TOOLS,
    ClaudeCodeClarifier,
    plan_to_json,
)
from seam_merge.sandbox.base import RunResult
from tests.gitfixture import make_repo
from tests.test_planner import DRAFT, FakeSandbox, result

RACING = {
    "decisions": [
        {"key": "dimension", "question": "2D or 3D?", "options": ["2D", "3D"],
         "recommended": "2D", "why": "the repo has no 3D engine; 2D ships sooner"},
        {"key": "network", "question": "Offline or online multiplayer?",
         "options": ["offline", "online"], "recommended": "offline",
         "why": "online needs a server the repo does not have"},
    ],
    "findings": ["The repository is empty."],
}


def test_a_clarifier_output_is_validated():
    clar = clarification_from_dict(RACING, cost_usd=0.1)
    assert [d.key for d in clar.decisions] == ["dimension", "network"]
    assert clar.decisions[0].chosen == "2D"  # unanswered: the recommendation
    assert clar.findings == ("The repository is empty.",) and clar.cost_usd == 0.1


def _with(**change):
    d = {**RACING["decisions"][0], **change}
    return {"decisions": [d], "findings": []}


@pytest.mark.parametrize("bad, why", [
    (_with(recommended="4D"), "not one of its options"),
    (_with(options=["2D"]), "at least 2"),
    (_with(options=["2D", "2D"]), "repeat"),
    (_with(key="Dimension"), "snake_case"),
    (_with(why=" "), "why must be non-empty"),
    ({"decisions": RACING["decisions"] * 1 + [RACING["decisions"][0]], "findings": []},
     "keys repeat"),
    ({"decisions": [{**RACING["decisions"][0], "key": f"k{i}"}
                    for i in range(MAX_DECISIONS + 1)]}, "at most"),
    ({"findings": []}, "decisions must be a list"),
])
def test_malformed_clarifications_are_refused(bad, why):
    with pytest.raises(ClarifyError, match=why):
        clarification_from_dict(bad)


def test_decisions_file_round_trips_and_answers_are_read(tmp_path):
    path = tmp_path / "d.json"
    path.write_text(decisions_to_json(clarification_from_dict(RACING), "make a racing game"))
    data = json.loads(path.read_text())
    assert [d["answer"] for d in data["decisions"]] == [None, None]
    data["decisions"][0]["answer"] = "3D"
    data["decisions"][1]["answer"] = "  "  # blank = unanswered
    path.write_text(json.dumps(data))
    goal, clar = load_decisions(path)
    assert goal == "make a racing game"
    assert [d.chosen for d in clar.decisions] == ["3D", "offline"]
    assert [d.answer for d in clar.decisions] == ["3D", None]


def test_an_answer_may_be_the_humans_own_words(tmp_path):
    path = tmp_path / "d.json"
    data = json.loads(decisions_to_json(clarification_from_dict(RACING), "g"))
    data["decisions"][0]["answer"] = "2.5D, isometric"
    path.write_text(json.dumps(data))
    assert load_decisions(path)[1].decisions[0].chosen == "2.5D, isometric"


def test_the_planner_goal_states_each_decision_and_marks_defaults():
    data = json.loads(decisions_to_json(clarification_from_dict(RACING), "make a racing game"))
    data["decisions"][0]["answer"] = "3D"
    clar = Clarification(tuple(decision_from_dict(d, answered=True) for d in data["decisions"]),
                         ("The repository is empty.",))
    goal = decided_goal("make a racing game", clar)
    assert goal.startswith("make a racing game")
    assert "- 2D or 3D? 3D\n" in goal  # answered: no marker
    assert "- Offline or online multiplayer? offline (no answer given: the recommended " \
           "default)" in goal
    assert "Facts found in the repository:\n- The repository is empty." in goal
    record = decisions_record(clar)
    assert record[0] == {"key": "dimension", "question": "2D or 3D?", "chosen": "3D",
                         "answered": True}
    assert record[1]["answered"] is False


def test_no_open_decisions_leaves_the_goal_as_it_is():
    assert decided_goal("fix the typo", Clarification(())) == "fix the typo"


def test_the_plan_file_records_the_decisions(tmp_path):
    from seam_merge.coordinator.lead import plan_from_dict
    from seam_merge.coordinator.planner import PlanDraft
    draft = PlanDraft(plan_from_dict(DRAFT))
    record = decisions_record(clarification_from_dict(RACING))
    data = json.loads(plan_to_json(draft, "g", record))
    assert data["decisions"] == record
    assert "decisions" not in json.loads(plan_to_json(draft, "g"))


# -- the Claude Code clarifier -------------------------------------------------------

def test_clarifier_runs_read_only_with_its_schema():
    c = ClaudeCodeClarifier(FakeSandbox(""), model="m")
    assert isinstance(c, Clarifier)
    argv = shlex.split(c.command("make a racing game"))
    assert set(argv[argv.index("--tools") + 1].split(",")) == set(PLANNER_TOOLS)
    assert json.loads(argv[argv.index("--json-schema") + 1]) == CLARIFY_SCHEMA
    assert "make a racing game" in argv[2] and argv[argv.index("--model") + 1] == "m"


def test_clarifier_returns_a_validated_clarification(tmp_path):
    clar = ClaudeCodeClarifier(FakeSandbox(result(structured_output=RACING))).clarify(
        "make a racing game", tmp_path)
    assert [d.key for d in clar.decisions] == ["dimension", "network"]
    assert clar.cost_usd == 0.4 and clar.usage.output_tokens == 900


@pytest.mark.parametrize("output, why", [
    (result(structured_output=_with(recommended="4D")), "invalid"),
    (result(is_error=True, result="budget"), "no clarification"),
    ("not json at all", "exit"),
])
def test_clarifier_failures_carry_their_cost(tmp_path, output, why):
    with pytest.raises(ClarifyFailed, match=why):
        ClaudeCodeClarifier(FakeSandbox(output)).clarify("g", tmp_path)


def test_clarifier_fails_on_a_failed_run(tmp_path):
    class Failing(FakeSandbox):
        def run(self, cmd, workdir, timeout):
            return RunResult(1, result(structured_output=RACING))
    with pytest.raises(ClarifyFailed):
        ClaudeCodeClarifier(Failing("")).clarify("g", tmp_path)


# -- the CLI ------------------------------------------------------------------------

def test_plan_needs_a_goal_or_decisions(tmp_path, capsys):
    repo = make_repo(tmp_path, {"a.py": ""})
    assert cli.main(["plan", "--repo", str(repo), "--out", str(tmp_path / "p.json"),
                     "--state-dir", str(tmp_path / "s")]) == 1
    assert "--decisions" in capsys.readouterr().err


def test_a_bad_decisions_file_fails_before_anything_is_spent(tmp_path, capsys, monkeypatch):
    for k in cli.AUTH_ENV:
        monkeypatch.delenv(k, raising=False)
    repo = make_repo(tmp_path, {"a.py": ""})
    bad = tmp_path / "d.json"
    bad.write_text(json.dumps({"goal_text": "g", "decisions": [_with(recommended="4D")
                                                                ["decisions"][0]]}))
    assert cli.main(["plan", "--repo", str(repo), "--decisions", str(bad),
                     "--out", str(tmp_path / "p.json"), "--state-dir", str(tmp_path / "s")]) == 1
    err = capsys.readouterr().err
    assert "ClarifyError" in err and "CLAUDE_CODE_OAUTH_TOKEN" not in err


def test_plan_goal_combines_decisions_and_an_extra_goal(tmp_path):
    path = tmp_path / "d.json"
    path.write_text(decisions_to_json(clarification_from_dict(RACING), "make a racing game"))
    ns = cli.argparse.Namespace(decisions=str(path), goal="keep it small", stack=None)
    goal, record, stack = cli.plan_goal(ns)
    assert goal.startswith("make a racing game\n\nAlso: keep it small\n\nDecisions")
    assert [r["key"] for r in record] == ["dimension", "network"] and stack == ()
    assert cli.plan_goal(cli.argparse.Namespace(decisions=None, goal="g", stack=None)) == \
        ("g", None, ())


def test_clarify_refuses_an_existing_out_file(tmp_path, capsys):
    repo = make_repo(tmp_path, {"a.py": ""})
    out = tmp_path / "d.json"
    out.write_text("{}")
    assert cli.main(["clarify", "--repo", str(repo), "--goal", "g", "--out", str(out),
                     "--state-dir", str(tmp_path / "s")]) == 1
    assert "exists" in capsys.readouterr().err


# -- the fixed stack (environment and versions) ---------------------------------------

def test_stack_items_split_on_lines_semicolons_and_comma_space():
    from seam_merge.coordinator.clarify import parse_stack
    assert parse_stack("Python 3.12; pygame 2.6, numpy>=1.26,<2\n  Node 22 ") == (
        "Python 3.12", "pygame 2.6", "numpy>=1.26,<2", "Node 22")
    assert parse_stack("") == parse_stack(None) == ()
    assert parse_stack("pygame 2.6, desktop (Windows, macOS, Linux)") == (
        "pygame 2.6", "desktop (Windows, macOS, Linux)")


def test_stack_reaches_the_goal_as_fixed_and_is_recorded(tmp_path):
    from seam_merge.coordinator.clarify import with_stack
    goal = with_stack("make a racing game", ("Python 3.12", "pygame 2.6"))
    assert "fixed by the human" in goal and "- Python 3.12\n- pygame 2.6" in goal
    assert with_stack("g", ()) == "g"
    # clarified under a stack: the file keeps it, and planning from it uses it
    path = tmp_path / "d.json"
    path.write_text(decisions_to_json(clarification_from_dict(RACING), "make a racing game",
                                      ("Python 3.12", "pygame 2.6")))
    assert json.loads(path.read_text())["stack"] == ["Python 3.12", "pygame 2.6"]
    goal, _, stack = cli.plan_goal(cli.argparse.Namespace(decisions=str(path), goal=None,
                                                          stack=None))
    assert stack == ("Python 3.12", "pygame 2.6") and "- pygame 2.6" in goal
    # --stack replaces the file's
    goal, _, stack = cli.plan_goal(cli.argparse.Namespace(decisions=str(path), goal=None,
                                                          stack="Python 3.13"))
    assert stack == ("Python 3.13",) and "pygame" not in goal
    goal, _, stack = cli.plan_goal(cli.argparse.Namespace(decisions=None, goal="g",
                                                          stack="Node 22"))
    assert goal == with_stack("g", ("Node 22",)) and stack == ("Node 22",)


def test_the_plan_file_records_the_stack():
    from seam_merge.coordinator.lead import plan_from_dict
    from seam_merge.coordinator.planner import PlanDraft
    data = json.loads(plan_to_json(PlanDraft(plan_from_dict(DRAFT)), "g", None, ("Node 22",)))
    assert data["stack"] == ["Node 22"]


def test_the_clarifier_is_told_not_to_ask_about_the_stack():
    assert "never ask about it" in ClaudeCodeClarifier(FakeSandbox("")).command("g")


def test_seam_research_writes_a_report_from_an_empty_dir_behind_an_open_proxy(
        tmp_path, monkeypatch, capsys):
    """In a container the researcher's proxy is the open one (it needs the web); the
    researcher is handed an empty directory, never the repository."""
    from seam_merge import cli
    from seam_merge.planners.claude_code import ResearchReport, research_cost
    seen = {}

    class FakeProxy:
        network, open = "seam-open", True

        def __init__(self, credential, image, token_cap=None, eng=None, open=False):
            seen["open"] = open

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def worker_env(self):
            return {"ANTHROPIC_BASE_URL": "http://proxy"}

    class FakeResearcher:
        def __init__(self, box, model=None, max_budget_usd=0.5):
            seen["network"] = box.network

        def research(self, question, empty_dir, context=""):
            seen["files"] = list(empty_dir.iterdir())
            return ResearchReport(question, "three.js is MIT",
                                  ({"url": "https://t", "title": "t"},), 0.12)

    monkeypatch.setattr(cli, "select_credential", lambda: "ANTHROPIC_API_KEY")
    monkeypatch.setattr(cli, "preflight_sandbox", lambda args, box: None)
    monkeypatch.setattr(cli, "check_proxy", lambda args, proxy, d: None)
    monkeypatch.setattr(cli, "_report_proxy", lambda proxy: None)
    monkeypatch.setattr(cli, "CredentialProxyContainer", FakeProxy)
    monkeypatch.setattr(cli, "ClaudeCodeResearcher", FakeResearcher)
    out = tmp_path / "r.md"
    assert cli.main(["research", "--state-dir", str(tmp_path / "s"), "--question",
                     "Which 3D library?", "--out", str(out)]) == 0
    assert seen == {"open": True, "network": "seam-open", "files": []}
    assert "three.js is MIT" in out.read_text() and research_cost(out.read_text()) == 0.12
    assert "--research" in capsys.readouterr().out
    assert cli.main(["research", "--state-dir", str(tmp_path / "s"), "--question", "q",
                     "--out", str(out)]) == 1  # never overwrites a report
