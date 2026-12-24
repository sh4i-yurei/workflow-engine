"""The routes and limits of the build workflow."""

from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
if ROOT.name == "mutants":
    ROOT = ROOT.parent


def workflow():
    return yaml.safe_load((ROOT / "workflows" / "build.yaml").read_text())["workflow"]


def steps():
    return {step["id"]: step for step in workflow()["steps"]}


def routes():
    """Every (step, exit, target) in the file."""
    # PyYAML reads the key `on` as the boolean True.
    return [
        (step["id"], exit, target)
        for step in workflow()["steps"]
        for exit, target in step["next_hop"].get(True, {}).items()
    ]


def test_a_slice_with_no_failure_ends_with_clean_up():
    entry = workflow()["entry"]["role"]
    step = next(s for s in workflow()["steps"] if s["actor_role"] == entry)
    taken = [step["id"]]
    while True:
        onward = [
            target
            for source, exit, target in routes()
            if source == taken[-1] and exit in ("handoff", "done")
        ]
        if not onward or onward[0] in taken:
            break
        taken.append(onward[0])

    assert taken == ["build", "review", "publish", "merge", "clean-up"]


def test_clean_up_belongs_to_the_owner_and_ends_the_run():
    step = steps().get("clean-up")

    assert step is not None
    assert step["actor_role"] == "owner"
    assert sorted(step["allowed_exits"]) == ["done", "waiting"]
    assert step["next_hop"] == {"mode": "forbid"}
    assert "gate" not in step


def test_only_a_finished_merge_leads_to_clean_up():
    into = [(source, exit) for source, exit, target in routes() if target == "clean-up"]
    out_of_merge = [
        (exit, target) for source, exit, target in routes() if source == "merge"
    ]

    assert into == [("merge", "done")]
    assert out_of_merge == [("done", "clean-up")]


def test_the_version_is_2():
    assert workflow()["version"] == 2


def test_the_loop_limit_keeps_the_same_room_for_fix_rounds():
    limit = workflow()["loop_guards"]["max_hops"]
    # A clean slice took three hops in version 1 and takes four now. A failed
    # review adds two and red CI adds three.
    unfit = [
        (failed_reviews, red_runs)
        for failed_reviews in range(10)
        for red_runs in range(7)
        if 3 + 2 * failed_reviews + 3 * red_runs <= 20
        and 4 + 2 * failed_reviews + 3 * red_runs > limit
    ]

    assert unfit == [], "(failed reviews, red CI runs) that no longer fit"
    assert limit == 21


def test_the_merge_step_keeps_its_exits_and_gate():
    step = steps()["merge"]

    assert sorted(step["allowed_exits"]) == ["done", "failed", "waiting"]
    assert step["gate"]["target"] == "operator"
    assert step["gate"]["evidence_ref"] == "PROOF.md"


def test_every_route_leads_to_a_step_and_failures_go_back_to_build():
    assert [route for route in routes() if route[2] not in steps()] == []
    assert ("review", "failed", "build") in routes()
    assert ("publish", "failed", "build") in routes()
