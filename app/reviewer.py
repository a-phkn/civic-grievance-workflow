"""REVIEWER: DFD 4.3 review decision (reject), DFD 5.4 Handle Exception
(retry / waive / cancel), DFD 6.0 reports. Scope: all complaints.

Phase 1 note: AI proposals (DFD 3.0) and acceptance (4.1, 4.2, 4.4) come in
a later phase; the demo complaint 101 is loaded already accepted."""
import psycopg
from datetime import datetime, timezone

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user

from .auth import role_required
from .db import audit, get_db, get_mongo
from .forms import ReasonForm
from .validate import validate, well_formed
from .workflow import WorkflowError, accept, load_vocabulary, send_to_review

bp = Blueprint("reviewer", __name__, url_prefix="/reviewer")


@bp.route("/complaints")
@role_required("REVIEWER")
def complaints():
    rows = get_db().execute(
        "SELECT p.*, c.created_at, left(c.description, 90) AS summary, u.name AS citizen "
        "FROM v_complaint_progress p JOIN complaint c USING (complaint_id) "
        "JOIN app_user u ON u.user_id = c.citizen_id ORDER BY c.created_at DESC").fetchall()
    return render_template("reviewer/complaints.html", rows=rows)


@bp.route("/complaints/<int:complaint_id>")
@role_required("REVIEWER")
def complaint_detail(complaint_id):
    conn = get_db()
    c = conn.execute("SELECT c.*, u.name AS citizen FROM complaint c "
                     "JOIN app_user u ON u.user_id = c.citizen_id WHERE complaint_id = %s",
                     (complaint_id,)).fetchone()
    if c is None:
        abort(404)
    tasks = conn.execute(
        "SELECT t.*, a.agency_name FROM task t JOIN agency a USING (agency_id) "
        "WHERE complaint_id = %s ORDER BY task_id", (complaint_id,)).fetchall()
    deps = conn.execute("SELECT * FROM task_dependency WHERE complaint_id = %s "
                        "ORDER BY dependent_task_id, prerequisite_task_id", (complaint_id,)).fetchall()
    history = conn.execute(
        "SELECT a.*, u.name AS who FROM audit_log a LEFT JOIN app_user u USING (user_id) "
        "WHERE a.complaint_id = %s OR a.task_id IN (SELECT task_id FROM task WHERE complaint_id = %s) "
        "ORDER BY a.created_at, a.audit_id", (complaint_id, complaint_id)).fetchall()
    raw = get_mongo().complaints_raw.find_one({"complaint_id": complaint_id}) or {}
    by_id = {t["task_id"]: t for t in tasks}
    waits_for = {}
    for d in deps:
        waits_for.setdefault(d["dependent_task_id"], []).append(by_id[d["prerequisite_task_id"]])
    proposal, options = None, []
    if c["intake_status"] == "UNDER_REVIEW":
        proposal = get_mongo().ai_proposals.find_one({"complaint_id": complaint_id}, sort=[("_id", -1)])
        options = sorted(load_vocabulary(conn))
    return render_template("reviewer/complaint_detail.html", c=c, tasks=tasks, waits_for=waits_for,
                           history=history, photos=raw.get("attachments", []),
                           reject_form=ReasonForm(prefix="reject"), accept_form=ReasonForm(prefix="accept"),
                           proposal=proposal, options=options,
                           editable=bool(proposal and well_formed(proposal) and proposal["proposed_tasks"]))


@bp.route("/complaints/<int:complaint_id>/accept-edited", methods=["POST"])
@role_required("REVIEWER")
def accept_edited(complaint_id):
    """DFD 4.3 -> 4.4: the reviewer's edited version is stored in D9 as a new proposal,
    checked by the same 4.1/4.2 rules (without the confidence floor: the reviewer decides),
    and then accepted. The original proposal stays in D9 as INVALID."""
    back = redirect(url_for("reviewer.complaint_detail", complaint_id=complaint_id))
    form = ReasonForm(prefix="accept")
    if not form.validate_on_submit():
        flash("Accepting an edited proposal needs a reason of 5 to 500 characters.", "error")
        return back
    conn, mongo = get_db(), get_mongo()
    row = conn.execute("SELECT intake_status FROM complaint WHERE complaint_id = %s", (complaint_id,)).fetchone()
    if row is None:
        abort(404)
    if row["intake_status"] != "UNDER_REVIEW":      # e.g. a double click: nothing more to do, nothing written
        flash("This complaint is no longer waiting for review.", "error")
        return back
    original = mongo.ai_proposals.find_one({"complaint_id": complaint_id}, sort=[("_id", -1)])
    if original is None:
        abort(404)
    if not well_formed(original) or not original["proposed_tasks"]:
        flash("This proposal has nothing that can be edited. Reject the complaint instead.", "error")
        return back
    vocab = load_vocabulary(conn)
    tasks = []
    for i, old in enumerate(original["proposed_tasks"]):
        if request.form.get(f"remove-{i}"):
            continue
        agency, _, code = request.form.get(f"target-{i}", "").partition("|")
        tasks.append({"label": old["label"], "agency": agency, "task_code": code,
                      "confidence": old["confidence"]})
    deps, bad = [], []
    for line in request.form.get("deps", "").splitlines():
        if line.strip():
            before, sep, after = (x.strip() for x in line.partition(">"))
            (deps if sep and before and after else bad).append({"before": before, "after": after} if sep else line)
    if bad:
        flash("Write each dependency as: first_label > second_label (one per line).", "error")
        return back
    edited = {"complaint_id": complaint_id, "model": "reviewer edit", "prompt_version": "none",
              "proposed_tasks": tasks, "proposed_dependencies": deps, "explanation": form.reason.data,
              "validation_status": "PENDING", "validation_errors": [],
              "edited_from": original["_id"], "created_at": datetime.now(timezone.utc)}
    errors = validate(edited, set(vocab), 0)
    if errors:
        flash("Not accepted: " + "; ".join(errors), "error")
        return back
    edited["_id"] = mongo.ai_proposals.insert_one(edited).inserted_id
    try:
        accept(conn, mongo, edited, user_id=current_user.id, reason=form.reason.data)
    except (WorkflowError, psycopg.Error) as e:
        mongo.ai_proposals.update_one({"_id": edited["_id"]}, {"$set": {"validation_status": "INVALID",
                                                                        "validation_errors": [str(e)[:200]]}})
        current_app.logger.exception("Reviewer acceptance failed")
        flash("Not accepted: the workflow could not be created.", "error")
        return back
    flash(f"Complaint #{complaint_id} accepted with your edited proposal.", "success")
    return back


@bp.route("/complaints/<int:complaint_id>/reject", methods=["POST"])
@role_required("REVIEWER")
def reject(complaint_id):
    """DFD 4.3 -> D2: intake_status = REJECTED, with a reason."""
    form = ReasonForm(prefix="reject")
    if not form.validate_on_submit():
        flash("Rejecting needs a reason of 5 to 500 characters.", "error")
        return redirect(url_for("reviewer.complaint_detail", complaint_id=complaint_id))
    conn = get_db()
    with conn.transaction():
        row = conn.execute("SELECT intake_status FROM complaint WHERE complaint_id = %s FOR UPDATE",
                           (complaint_id,)).fetchone()
        if row is None:
            abort(404)
        if row["intake_status"] not in ("PENDING", "UNDER_REVIEW"):
            flash(f"A complaint that is {row['intake_status']} cannot be rejected.", "error")
            return redirect(url_for("reviewer.complaint_detail", complaint_id=complaint_id))
        conn.execute("UPDATE complaint SET intake_status = 'REJECTED' WHERE complaint_id = %s",
                     (complaint_id,))
        audit(conn, "REJECT", user_id=current_user.id, complaint_id=complaint_id,
              old_status=row["intake_status"], new_status="REJECTED", reason=form.reason.data)
    try:   # DFD 4.3 -> D9: any proposal still open for this complaint becomes REJECTED
        get_mongo().ai_proposals.update_many(
            {"complaint_id": complaint_id, "validation_status": {"$in": ["PENDING", "INVALID"]}},
            {"$set": {"validation_status": "REJECTED"}})
    except Exception:
        current_app.logger.exception("D9 update failed after rejecting complaint %s", complaint_id)
    flash(f"Complaint #{complaint_id} rejected.", "success")
    return redirect(url_for("reviewer.complaint_detail", complaint_id=complaint_id))


@bp.route("/exceptions")
@role_required("REVIEWER")
def exceptions():
    """DFD 5.4 'exception alert': every FAILED task and every task on hold
    (BLOCKED_EXCEPTION), with the prerequisites that caused it."""
    conn = get_db()
    failed = conn.execute(
        "SELECT t.*, a.agency_name FROM task t JOIN agency a USING (agency_id) "
        "WHERE status = 'FAILED' ORDER BY task_id").fetchall()
    held = conn.execute(
        "SELECT t.*, a.agency_name FROM task t JOIN agency a USING (agency_id) "
        "WHERE status = 'BLOCKED_EXCEPTION' ORDER BY task_id").fetchall()
    prereqs = {}
    for h in held:
        prereqs[h["task_id"]] = conn.execute(
            "SELECT p.task_id, p.status, p.task_code FROM task_dependency d "
            "JOIN task p ON p.task_id = d.prerequisite_task_id WHERE d.dependent_task_id = %s "
            "ORDER BY p.task_id", (h["task_id"],)).fetchall()
    return render_template("reviewer/exceptions.html", failed=failed, held=held, prereqs=prereqs,
                           form=ReasonForm())


def _resolve(sql, params, ok_message):
    """Run one resolution function (db/schema.sql) with the reviewer's reason."""
    form = ReasonForm()
    if not form.validate_on_submit():
        flash("Every resolution needs a reason of 5 to 500 characters.", "error")
        return redirect(url_for("reviewer.exceptions"))
    conn = get_db()
    try:
        with conn.transaction():
            conn.execute(sql, (*params, current_user.id, form.reason.data))
    except (psycopg.errors.CheckViolation, psycopg.errors.RaiseException) as e:
        flash(f"Not done: {e.diag.message_primary}.", "error")
        return redirect(url_for("reviewer.exceptions"))
    flash(ok_message, "success")
    return redirect(url_for("reviewer.exceptions"))


@bp.route("/tasks/<int:task_id>/retry", methods=["POST"])
@role_required("REVIEWER")
def retry(task_id):
    return _resolve("SELECT fn_resolve_retry(%s, %s, %s)", (task_id,),
                    f"Task {task_id} is ready again with a new deadline.")


@bp.route("/tasks/<int:task_id>/cancel", methods=["POST"])
@role_required("REVIEWER")
def cancel(task_id):
    return _resolve("SELECT fn_resolve_cancel(%s, %s, %s)", (task_id,), f"Task {task_id} cancelled.")


@bp.route("/dependencies/<int:prereq>/<int:dependent>/waive", methods=["POST"])
@role_required("REVIEWER")
def waive(prereq, dependent):
    return _resolve("SELECT fn_resolve_waive(%s, %s, %s, %s)", (prereq, dependent),
                    f"Task {dependent} no longer waits for task {prereq}.")


@bp.route("/reports")
@role_required("REVIEWER")
def reports():
    """DFD 6.0 'report request / status report'."""
    conn = get_db()
    by_status = conn.execute("SELECT status, count(*) AS n FROM task GROUP BY status ORDER BY status").fetchall()
    by_agency = conn.execute(
        "SELECT a.agency_name, count(t.task_id) AS total, "
        "count(*) FILTER (WHERE t.status = 'COMPLETED') AS done "
        "FROM agency a LEFT JOIN task t USING (agency_id) GROUP BY a.agency_name ORDER BY a.agency_name").fetchall()
    overdue = conn.execute("SELECT o.*, a.agency_name FROM v_task_overdue o JOIN agency a USING (agency_id) "
                           "ORDER BY o.due_at").fetchall()
    intake = conn.execute("SELECT intake_status, count(*) AS n FROM complaint GROUP BY intake_status "
                          "ORDER BY intake_status").fetchall()
    # DFD 4.0 follow-up: complaints whose analysis never finished (model call failed or timed out).
    # PENDING is normal only while the request runs, so older than N minutes means "stuck".
    minutes = current_app.config["PENDING_ALERT_MINUTES"]
    stuck = conn.execute(
        "SELECT c.complaint_id, c.created_at, left(c.description, 90) AS summary FROM complaint c "
        "WHERE c.intake_status = 'PENDING' AND c.created_at < LOCALTIMESTAMP - make_interval(mins => %s) "
        "ORDER BY c.created_at", (minutes,)).fetchall()
    # The reviewer's own queue (4.3): complaints the automatic checks refused.
    awaiting = conn.execute("SELECT count(*) AS n FROM complaint WHERE intake_status = 'UNDER_REVIEW'").fetchone()["n"]
    # SLA: a COMPLETED task always has due_at (CHECK chk_task_deadline); on time = completed_at <= due_at.
    sla = conn.execute(
        "SELECT a.agency_name, count(t.task_id) AS completed, "
        "count(t.task_id) FILTER (WHERE t.completed_at <= t.due_at) AS on_time "
        "FROM agency a LEFT JOIN task t ON t.agency_id = a.agency_id AND t.status = 'COMPLETED' "
        "GROUP BY a.agency_name ORDER BY a.agency_name").fetchall()
    # Resolved vs open: only accepted complaints have tasks (v_complaint_progress.resolved).
    progress = conn.execute(
        "SELECT count(*) FILTER (WHERE resolved) AS resolved, "
        "count(*) FILTER (WHERE NOT resolved) AS open FROM v_complaint_progress "
        "WHERE intake_status = 'ACCEPTED'").fetchone()
    # Exception history: every failure and every step taken about one, from AUDIT_LOG (D7).
    exception_log = conn.execute(
        "SELECT a.created_at, a.action, a.task_id, a.old_status, a.new_status, a.reason, u.name AS who "
        "FROM audit_log a LEFT JOIN app_user u USING (user_id) "
        "WHERE a.action IN ('AUTO_EXCEPTION', 'AUTO_RECOVER', 'RETRY', 'WAIVE', 'CANCEL') "
        "   OR (a.action = 'STATUS_CHANGE' AND a.new_status = 'FAILED') "
        "ORDER BY a.audit_id DESC LIMIT 50").fetchall()
    return render_template("reviewer/reports.html", by_status=by_status, by_agency=by_agency,
                           overdue=overdue, intake=intake, stuck=stuck, minutes=minutes, awaiting=awaiting,
                           sla=sla, progress=progress, exception_log=exception_log)


@bp.route("/audit")
@role_required("REVIEWER")
def audit_log():
    """DFD 6.0: D7 AUDIT_LOG ('workflow history') -> status report -> Reviewer. Read-only, newest 100,
    optionally one action type (value passed as a query parameter, never pasted into the SQL)."""
    conn = get_db()
    actions = [r["action"] for r in conn.execute("SELECT DISTINCT action FROM audit_log ORDER BY action")]
    chosen = request.args.get("action", "")
    if chosen not in actions:
        chosen = ""
    rows = conn.execute(
        "SELECT a.created_at, a.action, a.complaint_id, a.task_id, a.old_status, a.new_status, a.reason, u.name AS who "
        "FROM audit_log a LEFT JOIN app_user u USING (user_id) "
        "WHERE (%s = '' OR a.action = %s) ORDER BY a.audit_id DESC LIMIT 100", (chosen, chosen)).fetchall()
    return render_template("reviewer/audit.html", rows=rows, actions=actions, chosen=chosen)
