"""DFD 4.0 against real PostgreSQL and MongoDB: 4.4 creates the workflow, a failed check
hands over to 4.3, a reviewer's edit is accepted. Reuses the fixtures of test_app.py.
Run:  python -m pytest -v tests/test_workflow.py   (env as for test_app.py)
"""
from datetime import datetime, timezone

import psycopg
from psycopg.rows import dict_row

from test_app import APP_DSN, app, client, login, mongo, sql, token  # noqa: F401  (fixtures)
from app import nlp, workflow

CFG = {"NLP_MIN_CONFIDENCE": 0.7}


def new_complaint():
    cid = sql("INSERT INTO complaint (citizen_id, description) VALUES (2, 'DEMO pipe and road') "
              "RETURNING complaint_id")[0][0]
    return cid


def put_proposal(cid, tasks, deps, **extra):
    doc = {"complaint_id": cid, "model": "test", "prompt_version": "v1", "proposed_tasks": tasks,
           "proposed_dependencies": deps, "validation_status": "PENDING", "validation_errors": [],
           "created_at": datetime.now(timezone.utc), **extra}
    return str(mongo().ai_proposals.insert_one(doc).inserted_id)


def t(label, agency, code, conf=0.9):
    return {"label": label, "agency": agency, "task_code": code, "confidence": conf}


GOOD = [t("pipe", "Water", "PIPE_REPAIR"), t("power", "Electricity", "SAFETY_CHECK"),
        t("road", "Roads", "ROAD_REPAIR")]
DEPS = [{"before": "pipe", "after": "road"}, {"before": "power", "after": "road"}]


def execute(query, params=None):
    """Like sql() but for statements that return no rows (UPDATE)."""
    from test_app import OWNER_DSN
    with psycopg.connect(OWNER_DSN, autocommit=True) as c:
        c.execute(query, params)


def run(app, fn):
    with app.app_context(), psycopg.connect(APP_DSN, autocommit=True, row_factory=dict_row) as conn:
        return fn(conn)


def test_valid_proposal_creates_the_workflow(app):
    cid = new_complaint()
    pid = put_proposal(cid, GOOD, DEPS)
    assert run(app, lambda c: workflow.process(c, mongo(), CFG, pid)) == "ACCEPTED"
    tasks = dict(sql("SELECT task_code, status FROM task WHERE complaint_id = %s", (cid,)))
    assert tasks == {"PIPE_REPAIR": "READY_FOR_DISPATCH", "SAFETY_CHECK": "READY_FOR_DISPATCH",
                     "ROAD_REPAIR": "BLOCKED"}
    assert sql("SELECT count(*) FROM task_dependency WHERE complaint_id = %s", (cid,))[0][0] == 2
    assert sql("SELECT intake_status, accepted_proposal_id FROM complaint WHERE complaint_id = %s",
               (cid,))[0] == ("ACCEPTED", pid)
    assert sql("SELECT user_id, action FROM audit_log WHERE complaint_id = %s AND action = 'ACCEPT'",
               (cid,))[0] == (None, "ACCEPT")
    assert mongo().ai_proposals.find_one({"complaint_id": cid})["validation_status"] == "ACCEPTED"
    # the unlock trigger works on tasks made this way: finishing both prerequisites frees the road task
    for code in ("PIPE_REPAIR", "SAFETY_CHECK"):
        execute("UPDATE task SET status = 'IN_PROGRESS' WHERE complaint_id = %s AND task_code = %s", (cid, code))
        execute("UPDATE task SET status = 'COMPLETED' WHERE complaint_id = %s AND task_code = %s", (cid, code))
    assert sql("SELECT status FROM task WHERE complaint_id = %s AND task_code = 'ROAD_REPAIR'",
               (cid,))[0][0] == "READY_FOR_DISPATCH"


def test_failed_check_goes_to_review_and_creates_nothing(app):
    cid = new_complaint()
    pid = put_proposal(cid, [t("a", "Water", "NOPE")], [])
    assert run(app, lambda c: workflow.process(c, mongo(), CFG, pid)) == "UNDER_REVIEW"
    assert sql("SELECT intake_status FROM complaint WHERE complaint_id = %s", (cid,))[0][0] == "UNDER_REVIEW"
    assert sql("SELECT count(*) FROM task WHERE complaint_id = %s", (cid,))[0][0] == 0
    d9 = mongo().ai_proposals.find_one({"complaint_id": cid})
    assert d9["validation_status"] == "INVALID" and d9["validation_errors"] == ["UNKNOWN_TASK_TYPE:Water/NOPE"]
    assert sql("SELECT count(*) FROM audit_log WHERE complaint_id = %s AND action = 'SEND_TO_REVIEW'",
               (cid,))[0][0] == 1


def test_a_failure_halfway_rolls_everything_back(app):
    """accept() is all-or-nothing: the second task breaks the foreign key, so the first
    task must not stay behind and the complaint must stay PENDING."""
    cid = new_complaint()
    prop = {"_id": None, "complaint_id": cid, "proposed_tasks": [t("a", "Water", "PIPE_REPAIR"),
            t("b", "Water", "ROAD_REPAIR")], "proposed_dependencies": []}
    prop["_id"] = mongo().ai_proposals.insert_one({"complaint_id": cid}).inserted_id
    try:
        run(app, lambda c: workflow.accept(c, mongo(), prop))
    except Exception:
        pass
    else:
        raise AssertionError("expected a failure")
    assert sql("SELECT count(*) FROM task WHERE complaint_id = %s", (cid,))[0][0] == 0
    assert sql("SELECT intake_status FROM complaint WHERE complaint_id = %s", (cid,))[0][0] == "PENDING"


def test_reviewer_edit_is_accepted_and_original_stays_invalid(client, app):
    cid = new_complaint()
    pid = put_proposal(cid, [t("a", "Water", "PIPE_REPAIR", 0.4), t("b", "Roads", "ROAD_REPAIR", 0.9)],
                       [{"before": "a", "after": "b"}])
    assert run(app, lambda c: workflow.process(c, mongo(), CFG, pid)) == "UNDER_REVIEW"   # low confidence
    login(client, "reviewer@civic.demo")
    page = client.get(f"/reviewer/complaints/{cid}").get_data(as_text=True)
    assert "LOW_CONFIDENCE:a" in page and "Accept edited proposal" in page
    r = client.post(f"/reviewer/complaints/{cid}/accept-edited", data={
        "accept-csrf_token": token(client, f"/reviewer/complaints/{cid}"),
        "accept-reason": "Checked the photo, both tasks are needed.",
        "target-0": "Water|PIPE_REPAIR", "target-1": "Roads|ROAD_REPAIR", "deps": "a > b"})
    assert r.status_code == 302
    assert sql("SELECT intake_status FROM complaint WHERE complaint_id = %s", (cid,))[0][0] == "ACCEPTED"
    docs = list(mongo().ai_proposals.find({"complaint_id": cid}).sort("_id", 1))
    assert [d["validation_status"] for d in docs] == ["INVALID", "ACCEPTED"]
    assert str(docs[1]["edited_from"]) == pid
    assert sql("SELECT accepted_proposal_id FROM complaint WHERE complaint_id = %s", (cid,))[0][0] == str(docs[1]["_id"])
    assert sql("SELECT user_id IS NOT NULL, reason FROM audit_log WHERE complaint_id = %s AND action = 'ACCEPT'",
               (cid,))[0] == (True, "Checked the photo, both tasks are needed.")      # the reviewer's own reason is in the log


def test_reviewer_edit_that_still_fails_changes_nothing(client, app):
    cid = new_complaint()
    pid = put_proposal(cid, [t("a", "Water", "PIPE_REPAIR", 0.4), t("b", "Roads", "ROAD_REPAIR")],
                       [{"before": "a", "after": "b"}])
    run(app, lambda c: workflow.process(c, mongo(), CFG, pid))
    login(client, "reviewer@civic.demo")
    page = client.get(f"/reviewer/complaints/{cid}").get_data(as_text=True)
    client.post(f"/reviewer/complaints/{cid}/accept-edited", data={
        "accept-csrf_token": token(client, f"/reviewer/complaints/{cid}"), "accept-reason": "Trying a cycle on purpose.",
        "target-0": "Water|PIPE_REPAIR", "target-1": "Roads|ROAD_REPAIR", "deps": "a > b\nb > a"})
    assert sql("SELECT intake_status FROM complaint WHERE complaint_id = %s", (cid,))[0][0] == "UNDER_REVIEW"
    assert sql("SELECT count(*) FROM task WHERE complaint_id = %s", (cid,))[0][0] == 0



def test_rejecting_a_reviewed_complaint_marks_the_proposal_rejected(client, app):
    """DFD 4.3 writes D9 INVALID/REJECTED and D2 REJECTED."""
    cid = new_complaint()
    pid = put_proposal(cid, [t("a", "Water", "NOPE")], [])
    run(app, lambda c: workflow.process(c, mongo(), CFG, pid))
    login(client, "reviewer@civic.demo")
    client.post(f"/reviewer/complaints/{cid}/reject", data={
        "reject-csrf_token": token(client, f"/reviewer/complaints/{cid}"),
        "reject-reason": "Not something the agencies can act on."})
    assert sql("SELECT intake_status FROM complaint WHERE complaint_id = %s", (cid,))[0][0] == "REJECTED"
    assert mongo().ai_proposals.find_one({"complaint_id": cid})["validation_status"] == "REJECTED"


def submit(client, text):
    login(client, "citizen@civic.demo")
    return client.post("/citizen/complaints/new", data={
        "csrf_token": token(client, "/citizen/complaints/new"), "description": text})


def newest_complaint():
    return sql("SELECT max(complaint_id) FROM complaint")[0][0]


def fake_model(reply):
    def call(cfg, prompt):
        if isinstance(reply, Exception):
            raise reply
        return reply
    return call


GOOD_REPLY = {"tasks": [t("pipe", "Water", "PIPE_REPAIR", 0.95)], "dependencies": [], "explanation": "ok"}


def test_submitting_a_complaint_runs_the_whole_chain(client, app, monkeypatch):
    """DFD 2.0 -> 3.0 -> 4.1 -> 4.2 -> 4.4 with a fake model."""
    app.config["GEMINI_API_KEY"] = "test"
    monkeypatch.setattr(nlp, "_call_model", fake_model(GOOD_REPLY))
    assert submit(client, "DEMO: water pipe burst near the school gate").status_code == 302
    cid = newest_complaint()
    assert sql("SELECT intake_status FROM complaint WHERE complaint_id = %s", (cid,))[0][0] == "ACCEPTED"
    assert sql("SELECT task_code, status FROM task WHERE complaint_id = %s", (cid,)) == [("PIPE_REPAIR", "READY_FOR_DISPATCH")]
    d9 = mongo().ai_proposals.find_one({"complaint_id": cid})        # the D9 document has every field of the design
    assert d9["validation_status"] == "ACCEPTED" and d9["model"] and d9["prompt_version"] == "v1"
    assert d9["explanation"] == "ok" and d9["created_at"] and str(d9["_id"]) == sql(
        "SELECT accepted_proposal_id FROM complaint WHERE complaint_id = %s", (cid,))[0][0]


def test_empty_proposal_goes_to_the_reviewer(client, app, monkeypatch):
    app.config["GEMINI_API_KEY"] = "test"
    monkeypatch.setattr(nlp, "_call_model", fake_model({"tasks": [], "dependencies": [], "explanation": "nothing fits"}))
    submit(client, "DEMO: asdf qwerty nothing real here")
    cid = newest_complaint()
    assert sql("SELECT intake_status FROM complaint WHERE complaint_id = %s", (cid,))[0][0] == "UNDER_REVIEW"
    assert mongo().ai_proposals.find_one({"complaint_id": cid})["validation_errors"] == ["EMPTY_PROPOSAL"]


def test_model_failure_leaves_the_complaint_pending(client, app, monkeypatch):
    app.config["GEMINI_API_KEY"] = "test"
    monkeypatch.setattr(nlp, "_call_model", fake_model(RuntimeError("503 UNAVAILABLE")))
    assert submit(client, "DEMO: water pipe burst near the school gate").status_code == 302   # citizen still gets in
    cid = newest_complaint()
    assert sql("SELECT intake_status FROM complaint WHERE complaint_id = %s", (cid,))[0][0] == "PENDING"
    assert mongo().ai_proposals.count_documents({"complaint_id": cid}) == 0


def test_no_key_means_no_analysis(client, app, monkeypatch):
    app.config["GEMINI_API_KEY"] = ""
    monkeypatch.setattr(nlp, "_call_model", fake_model(RuntimeError("must not be called")))
    submit(client, "DEMO: water pipe burst near the school gate")
    assert sql("SELECT intake_status FROM complaint WHERE complaint_id = %s", (newest_complaint(),))[0][0] == "PENDING"


def test_reports_show_stuck_review_sla_resolved_and_exceptions(client, app):
    """DFD 6.0 reports on real data: one old PENDING, one UNDER_REVIEW, demo tasks, one failure."""
    old = new_complaint()
    execute("UPDATE complaint SET created_at = LOCALTIMESTAMP - interval '10 minutes' WHERE complaint_id = %s", (old,))
    fresh = new_complaint()                               # PENDING but young: must not be listed
    pid = put_proposal(new_complaint(), [t("a", "Water", "NOPE")], [])
    run(app, lambda c: workflow.process(c, mongo(), CFG, pid))   # -> UNDER_REVIEW
    # demo complaint 101: task 1 finishes on time, task 2 fails (exception history, task 3 held)
    execute("UPDATE task SET status = 'IN_PROGRESS' WHERE task_id IN (1, 2)")
    execute("UPDATE task SET status = 'COMPLETED' WHERE task_id = 1")
    execute("UPDATE task SET status = 'FAILED' WHERE task_id = 2")
    login(client, "reviewer@civic.demo")
    page = client.get("/reviewer/reports").get_data(as_text=True)
    assert f"#{old}" in page and f"#{fresh}" not in page.split("Exception history")[0].split("Pending after")[1]
    assert "Pending after 5 minutes" in page
    assert "Waiting for review" in page and "Deadlines met" in page and "Resolved or open" in page
    assert "AUTO_EXCEPTION" in page and "FAILED" in page


def test_reconcile_script_finds_and_repairs_out_of_step_proposals(app):
    """A failed D9 write after a PostgreSQL commit leaves them disagreeing; the script lists, then repairs."""
    import os
    import subprocess
    import sys
    from bson import ObjectId
    # 1. accepted complaint whose D9 document was never marked ACCEPTED
    c1 = new_complaint()
    p1 = put_proposal(c1, GOOD, DEPS)
    run(app, lambda c: workflow.process(c, mongo(), CFG, p1))
    mongo().ai_proposals.update_one({"_id": ObjectId(p1)}, {"$set": {"validation_status": "PENDING"}})
    # 2. complaint under review whose document is still PENDING
    c2 = new_complaint()
    p2 = put_proposal(c2, [t("a", "Water", "NOPE")], [])
    run(app, lambda c: workflow.process(c, mongo(), CFG, p2))
    mongo().ai_proposals.update_one({"_id": ObjectId(p2)}, {"$set": {"validation_status": "PENDING"}})
    env = {**os.environ, "DATABASE_URL": APP_DSN}
    script = str(__import__("pathlib").Path(__file__).resolve().parent.parent / "db" / "reconcile_proposals.py")

    def run_script(*args):
        return subprocess.run([sys.executable, script, *args], capture_output=True, text=True, env=env, check=True).stdout
    dry = run_script()
    assert f"complaint {c1}" in dry and f"complaint {c2}" in dry and "nothing changed" in dry
    assert mongo().ai_proposals.find_one({"_id": ObjectId(p1)})["validation_status"] == "PENDING"      # dry run changed nothing
    fixed = run_script("--fix")
    assert "2 repaired" in fixed
    assert mongo().ai_proposals.find_one({"_id": ObjectId(p1)})["validation_status"] == "ACCEPTED"
    assert mongo().ai_proposals.find_one({"_id": ObjectId(p2)})["validation_status"] == "INVALID"
    assert "0 problem(s) found" in run_script()


def test_malformed_model_reply_goes_to_review_without_breaking_the_page(client, app, monkeypatch):
    app.config["GEMINI_API_KEY"] = "test"
    monkeypatch.setattr(nlp, "_call_model", fake_model({"tasks": "not a list"}))
    assert submit(client, "DEMO: water pipe burst near the school gate").status_code == 302
    cid = newest_complaint()
    assert sql("SELECT intake_status FROM complaint WHERE complaint_id = %s", (cid,))[0][0] == "UNDER_REVIEW"
    assert mongo().ai_proposals.find_one({"complaint_id": cid})["validation_errors"] == ["MALFORMED"]
    client.post("/logout", data={"csrf_token": token(client, "/citizen/complaints")})
    login(client, "reviewer@civic.demo")
    page = client.get(f"/reviewer/complaints/{cid}")
    assert page.status_code == 200 and "Accept edited proposal" not in page.get_data(as_text=True)
    r = client.post(f"/reviewer/complaints/{cid}/accept-edited", data={
        "accept-csrf_token": token(client, f"/reviewer/complaints/{cid}"), "accept-reason": "Trying anyway here.", "deps": ""})
    assert r.status_code == 302 and sql("SELECT count(*) FROM task WHERE complaint_id = %s", (cid,))[0][0] == 0


def test_model_text_is_escaped_in_the_reviewer_page(client, app):
    """OWASP LLM05: model output is shown HTML-encoded, so a script in it never runs."""
    cid = new_complaint()
    pid = put_proposal(cid, [t("a", "Water", "NOPE")], [], explanation="<script>alert('x')</script>")
    run(app, lambda c: workflow.process(c, mongo(), CFG, pid))
    login(client, "reviewer@civic.demo")
    body = client.get(f"/reviewer/complaints/{cid}").get_data(as_text=True)
    assert "<script>alert" not in body and "&lt;script&gt;" in body


def test_only_a_reviewer_can_use_the_edit_route(client, app):
    cid = new_complaint()
    pid = put_proposal(cid, [t("a", "Water", "NOPE")], [])
    run(app, lambda c: workflow.process(c, mongo(), CFG, pid))
    login(client, "citizen@civic.demo")
    r = client.post(f"/reviewer/complaints/{cid}/accept-edited", data={
        "accept-csrf_token": token(client, "/citizen/complaints/new"), "accept-reason": "I am a citizen.",
        "target-0": "Water|PIPE_REPAIR", "deps": ""})
    assert r.status_code == 403
    assert sql("SELECT intake_status FROM complaint WHERE complaint_id = %s", (cid,))[0][0] == "UNDER_REVIEW"
    assert client.post(f"/reviewer/complaints/{cid}/accept-edited", data={}).status_code == 400   # no CSRF token
    client.post("/logout", data={"csrf_token": token(client, "/citizen/complaints")})
    anon = client.post(f"/reviewer/complaints/{cid}/accept-edited", data={})
    assert anon.status_code in (302, 400)                                                         # anonymous: refused too
    assert sql("SELECT count(*) FROM task WHERE complaint_id = %s", (cid,))[0][0] == 0


def test_submitting_the_edit_twice_creates_the_workflow_once(client, app):
    """A double click must not make duplicate tasks, audit rows or extra proposals."""
    cid = new_complaint()
    pid = put_proposal(cid, [t("a", "Water", "PIPE_REPAIR", 0.4)], [])
    run(app, lambda c: workflow.process(c, mongo(), CFG, pid))            # low confidence -> review
    login(client, "reviewer@civic.demo")
    data = {"accept-reason": "Looks right to me.", "target-0": "Water|PIPE_REPAIR", "deps": ""}
    for _ in range(2):
        client.post(f"/reviewer/complaints/{cid}/accept-edited", data={
            **data, "accept-csrf_token": token(client, f"/reviewer/complaints/{cid}")})
    assert sql("SELECT count(*) FROM task WHERE complaint_id = %s", (cid,))[0][0] == 1
    assert sql("SELECT count(*) FROM audit_log WHERE complaint_id = %s AND action = 'ACCEPT'", (cid,))[0][0] == 1
    assert mongo().ai_proposals.count_documents({"complaint_id": cid}) == 2       # original + one edited version


def test_audit_log_page_is_reviewer_only_read_only_and_filterable(client):
    """DFD 6.0: D7 'workflow history' -> reviewer. Others are refused (and the refusal is itself audited)."""
    login(client, "citizen@civic.demo")
    assert client.get("/reviewer/audit").status_code == 403
    client.post("/logout", data={"csrf_token": token(client, "/citizen/complaints")})
    assert client.get("/reviewer/audit").status_code == 302                                    # anonymous -> login
    login(client, "reviewer@civic.demo")
    page = client.get("/reviewer/audit")
    assert page.status_code == 200 and "<td>ACCESS_DENIED</td>" in page.get_data(as_text=True)   # the citizen's attempt
    import re
    only = client.get("/reviewer/audit?action=ACCESS_DENIED").get_data(as_text=True)
    assert set(re.findall(r"<td>([A-Z_]{5,})</td>", only)) == {"ACCESS_DENIED"}                  # every row is that action
    odd = client.get("/reviewer/audit?action=x%27%3B%20DROP%20TABLE%20audit_log%3B--")           # not a known action: ignored
    assert odd.status_code == 200
    assert client.post("/reviewer/audit", data={}).status_code in (400, 405)                   # no way to write
    assert sql("SELECT count(*) FROM audit_log")[0][0] > 0
