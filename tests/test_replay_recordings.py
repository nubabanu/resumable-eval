# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Zuhal Karadavut

"""Replay the committed recordings after the CI cut, with no worker and no model call.

CI kills the worker after 400 of 1,034 recorded answers. This checks the same cut from
data/q4_k_m.json and data/f16.json: a replay rebuilds the budget and the summary from the
start, saves the finished rows again, and still counts each question once.
"""

import math
from dataclasses import replace

from resumable_eval import store
from resumable_eval.activities import recorded_answers
from resumable_eval.budget import Budget, worst_case
from resumable_eval.faults import planned_fault
from resumable_eval.shared import FALLBACK, PRIMARY, Result, RunConfig, Summary, cost
from resumable_eval.workflow import EvalWorkflow

QUESTIONS = 1034  # every recorded answer; the CI crash-test uses this many
KILL_AFTER = 400  # results already saved when CI kills the worker


def recorded_result(cfg: RunConfig, question_id: int) -> Result:
    """The row the workflow stores: the primary's recorded answer, or the fallback's if every attempt faults."""
    attempts = range(1, cfg.max_attempts + 1)
    faults = [planned_fault(cfg.seed, cfg.primary.name, question_id, attempt, cfg.faults) for attempt in attempts]
    if all(faults):
        provider, used_fallback, attempt = cfg.fallback, True, 1
    else:
        provider, used_fallback, attempt = cfg.primary, False, faults.index(None) + 1
    row = recorded_answers(provider.name)[question_id]
    price = cost(int(row["prompt_tokens"]), int(row["generated_tokens"]), provider)
    return Result(
        cfg.run_id,
        question_id,
        provider.name,
        attempt,
        used_fallback,
        str(row["sql"]),
        bool(row["correct"]),
        price,
    )


def play(cfg: RunConfig, rows: list[Result]) -> Summary:
    """The workflow's budget and count, in question order, starting from an empty summary.

    A worker that takes over after a kill replays the history this way: nothing already counted is added again.
    """
    wf = EvalWorkflow()
    wf.summary.run_id = cfg.run_id
    budget = Budget(cfg.budget, worst_case(cfg), reserve=True)
    by_id = {row.question_id: row for row in rows}
    status, done = "completed", 0
    while done < cfg.questions:
        taken = budget.take(min(cfg.in_flight, cfg.questions - done))
        if taken == 0:
            status = f"budget exhausted after question {done}"
            break
        for question_id in range(done, done + taken):
            result = by_id[question_id]
            budget.settle(result.cost)
            wf.count(result, budget.spent)
        done += taken
    wf.summary.status = status
    return wf.summary


def row_key(rows: list[Result]) -> list[tuple[int, str, bool, str, bool, float, str]]:
    return [(r.question_id, r.provider, r.used_fallback, r.sql, r.correct, r.cost, r.error) for r in rows]


def test_a_replay_after_a_kill_at_400_counts_each_question_once(tmp_path):
    assert set(recorded_answers(PRIMARY.name)) == set(recorded_answers(FALLBACK.name)) == set(range(QUESTIONS))
    cfg = RunConfig("uninterrupted", questions=QUESTIONS, budget=1.0)
    results = [recorded_result(cfg, question_id) for question_id in range(QUESTIONS)]
    uninterrupted = play(cfg, results)

    run_id = "replay"
    db = tmp_path / "results.db"
    prefix = [replace(result, run_id=run_id) for result in results[:KILL_AFTER]]
    tail = [replace(result, run_id=run_id) for result in results[KILL_AFTER:]]
    for result in prefix:
        store.save_result(db, result)
    assert store.count_results(db, run_id) == KILL_AFTER
    assert [row.question_id for row in store.results(db, run_id)] == list(range(KILL_AFTER))

    # Replay of the saves that finished before the kill: the first write of each question wins.
    for result in prefix:
        store.save_result(db, result)
    assert store.count_results(db, run_id) == KILL_AFTER
    for result in tail:
        store.save_result(db, result)
    stored = store.results(db, run_id)
    assert [row.question_id for row in stored] == list(range(QUESTIONS))

    replayed = play(replace(cfg, run_id=run_id), stored)
    assert replace(replayed, run_id="") == replace(uninterrupted, run_id="")
    assert row_key(stored) == row_key(results)
    assert replayed.answered + replayed.unanswered - len({row.question_id for row in stored}) == 0
    assert (replayed.status, replayed.answered, replayed.correct, replayed.used_fallback, replayed.unanswered) == (
        "completed",
        QUESTIONS,
        616,
        20,
        0,
    )
    assert f"{replayed.spent:.4f}" == "0.5492"
    assert replayed.spent <= cfg.budget
    assert math.isclose(replayed.spent, math.fsum(row.cost for row in stored))
    primary_correct = sum(bool(recorded_answers(PRIMARY.name)[q]["correct"]) for q in range(QUESTIONS))
    assert primary_correct == 614
