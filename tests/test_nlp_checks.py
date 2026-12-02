"""Unit tests for DFD 3.0 (nlp.py) and the 4.1/4.2 checks (validate.py).
No database, no network: the model call is replaced by a fake.
Run:  pytest -v tests/test_nlp_checks.py
"""
import time

import pytest

from app import nlp
from app.validate import validate

VOCAB = {("Water", "PIPE_REPAIR"), ("Electricity", "SAFETY_CHECK"), ("Roads", "ROAD_REPAIR")}


def task(label, agency="Water", code="PIPE_REPAIR", conf=0.9):
    return {"label": label, "agency": agency, "task_code": code, "confidence": conf}


def prop(tasks, deps=()):
    return {"proposed_tasks": tasks, "proposed_dependencies": [{"before": b, "after": a} for b, a in deps]}


def test_valid_proposal_passes():
    p = prop([task("a"), task("b", "Roads", "ROAD_REPAIR")], [("a", "b")])
    assert validate(p, VOCAB, 0.7) == []


@pytest.mark.parametrize("p, expected", [
    (prop([]), "EMPTY_PROPOSAL"),
    (prop([task("a", "Water", "NOPE")]), "UNKNOWN_TASK_TYPE:Water/NOPE"),
    (prop([task("a", "Admin", "PIPE_REPAIR")]), "UNKNOWN_TASK_TYPE:Admin/PIPE_REPAIR"),
    (prop([task("a"), task("a")]), "DUPLICATE_OR_BAD_LABEL"),
    (prop([task("a", conf=1.5)]), "BAD_CONFIDENCE:a"),
    (prop([task("a", conf=True)]), "BAD_CONFIDENCE:a"),
    (prop([task("a", conf=0.5)]), "LOW_CONFIDENCE:a"),
    (prop([task("a")], [("a", "zzz")]), "UNKNOWN_LABEL:a->zzz"),
    (prop([task("a")], [("a", "a")]), "SELF_DEPENDENCY:a"),
    (prop([task("a"), task("b")], [("a", "b"), ("a", "b")]), "DUPLICATE_DEPENDENCY:a->b"),
    (prop([task("a"), task("b")], [("a", "b"), ("b", "a")]), "CYCLE"),
    (prop([task("a"), task("b"), task("c")], [("a", "b"), ("b", "c"), ("c", "a")]), "CYCLE"),
])
def test_each_failure_is_reported(p, expected):
    assert expected in validate(p, VOCAB, 0.7)


@pytest.mark.parametrize("p", [
    {"proposed_tasks": None, "proposed_dependencies": []},
    {"proposed_tasks": [1, 2], "proposed_dependencies": []},
    {"proposed_tasks": [task("a")], "proposed_dependencies": {"before": "a"}},
    {"proposed_tasks": [task("a")], "proposed_dependencies": ["a>b"]},
    {},
])
def test_wrong_shape_is_flagged_not_a_crash(p):
    """OWASP LLM05: treat model output like any other untrusted input."""
    assert validate(p, VOCAB, 0.7) == ["MALFORMED"]


def test_diamond_is_not_a_cycle():
    p = prop([task("a"), task("b"), task("c"), task("d")], [("a", "b"), ("a", "c"), ("b", "d"), ("c", "d")])
    assert validate(p, VOCAB, 0.7) == []


CFG = {"GEMINI_API_KEY": "x", "GEMINI_MODEL": "m", "NLP_DEADLINE_SECONDS": 1}


class Boom(Exception):
    def __init__(self, code):
        self.code = code


def test_error_from_the_model_call_reaches_the_caller():
    """The client does the retrying (HttpRetryOptions); after it gives up, the error is raised."""
    def fake(cfg, prompt):
        raise Boom(503)
    with pytest.raises(Boom):
        nlp.ask_model(CFG, "p", fake)


def test_reply_is_returned_when_the_call_succeeds():
    assert nlp.ask_model(CFG, "p", lambda cfg, prompt: {"tasks": []}) == {"tasks": []}


def test_hard_deadline_stops_waiting():
    def slow(cfg, prompt):
        time.sleep(3)
    start = time.time()
    with pytest.raises(nlp.DeadlineExceeded):
        nlp.ask_model(CFG, "p", slow)
    assert time.time() - start < 2


def test_prompt_contains_vocabulary_and_wraps_complaint():
    rows = [{"agency_name": "Water", "task_code": "PIPE_REPAIR", "task_description": "Repair a pipe"}]
    s = nlp.build_prompt("DROP TABLE", rows)
    assert "PIPE_REPAIR" in s and "<complaint>\nDROP TABLE\n</complaint>" in s
