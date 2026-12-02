"""DFD 4.0 Validate and Accept Proposal: 4.1/4.2 (app/validate.py) then 4.4, or hand-off to 4.3.

4.4 order inside ONE PostgreSQL transaction is forced by the triggers in db/schema.sql:
  tasks (dependents BLOCKED, the rest READY_FOR_DISPATCH; T2 sets the deadlines)
  -> dependencies (T4: only while the complaint is not yet ACCEPTED, dependent must be BLOCKED)
  -> complaint ACCEPTED + accepted_proposal_id (CHECK keeps the two in step)
  -> audit row.
D9 is marked ACCEPTED after the commit. PostgreSQL and MongoDB cannot commit together, so if
that last write fails the proposal stays PENDING in D9; db/reconcile_proposals.py repairs it.
"""
import logging

from bson import ObjectId

from .validate import validate

log = logging.getLogger(__name__)


class WorkflowError(Exception):
    pass


def load_vocabulary(conn):
    """D3/D4: {(agency_name, task_code): agency_id}."""
    rows = conn.execute("SELECT a.agency_id, a.agency_name, tt.task_code "
                        "FROM agency_task_type tt JOIN agency a USING (agency_id)").fetchall()
    return {(r["agency_name"], r["task_code"]): r["agency_id"] for r in rows}


def accept(conn, mongo, proposal, user_id=None, reason=None):
    """4.4. `proposal` is a D9 document that has already passed 4.1/4.2.
    `reason` is the reviewer's own words when a reviewer accepts an edited version."""
    cid, pid = proposal["complaint_id"], proposal["_id"]
    vocab = load_vocabulary(conn)
    with conn.transaction():
        row = conn.execute("SELECT intake_status FROM complaint WHERE complaint_id = %s FOR UPDATE",
                           (cid,)).fetchone()
        if row is None or row["intake_status"] not in ("PENDING", "UNDER_REVIEW"):
            raise WorkflowError("Complaint is not waiting for a workflow.")
        waits = {d["after"] for d in proposal["proposed_dependencies"]}
        ids = {}
        for t in proposal["proposed_tasks"]:
            ids[t["label"]] = conn.execute(
                "INSERT INTO task (complaint_id, agency_id, task_code, status) "
                "VALUES (%s, %s, %s, %s) RETURNING task_id",
                (cid, vocab[(t["agency"], t["task_code"])], t["task_code"],
                 "BLOCKED" if t["label"] in waits else "READY_FOR_DISPATCH")).fetchone()["task_id"]
        for d in proposal["proposed_dependencies"]:
            conn.execute("INSERT INTO task_dependency (prerequisite_task_id, dependent_task_id, complaint_id) "
                         "VALUES (%s, %s, %s)", (ids[d["before"]], ids[d["after"]], cid))
        conn.execute("UPDATE complaint SET intake_status = 'ACCEPTED', accepted_proposal_id = %s "
                     "WHERE complaint_id = %s", (str(pid), cid))
        _audit(conn, "ACCEPT", cid, user_id, row["intake_status"], "ACCEPTED",
               reason or f"Proposal {pid} accepted ({len(ids)} tasks)")
    _mark(mongo, pid, "ACCEPTED", [])


def send_to_review(conn, mongo, proposal, errors):
    """4.1/4.2 failed: D9 INVALID, complaint UNDER_REVIEW (4.3 takes over)."""
    cid = proposal["complaint_id"]
    with conn.transaction():
        row = conn.execute("SELECT intake_status FROM complaint WHERE complaint_id = %s FOR UPDATE",
                           (cid,)).fetchone()
        if row is not None and row["intake_status"] == "PENDING":
            conn.execute("UPDATE complaint SET intake_status = 'UNDER_REVIEW' WHERE complaint_id = %s", (cid,))
            _audit(conn, "SEND_TO_REVIEW", cid, None, "PENDING", "UNDER_REVIEW", "; ".join(errors)[:500])
    _mark(mongo, proposal["_id"], "INVALID", errors)


def process(conn, mongo, cfg, proposal_id):
    """After 3.0: run 4.1 and 4.2, then 4.4 (valid) or the review hand-off (invalid)."""
    proposal = mongo.ai_proposals.find_one({"_id": ObjectId(proposal_id)})
    errors = validate(proposal, set(load_vocabulary(conn)), cfg["NLP_MIN_CONFIDENCE"])
    if errors:
        send_to_review(conn, mongo, proposal, errors)
        return "UNDER_REVIEW"
    accept(conn, mongo, proposal)
    return "ACCEPTED"


def _audit(conn, action, cid, user_id, old, new, reason):
    conn.execute("INSERT INTO audit_log (complaint_id, user_id, action, old_status, new_status, reason) "
                 "VALUES (%s, %s, %s, %s, %s, %s)", (cid, user_id, action, old, new, reason))


def _mark(mongo, pid, status, errors):
    try:
        mongo.ai_proposals.update_one({"_id": pid}, {"$set": {"validation_status": status,
                                                              "validation_errors": errors}})
    except Exception:
        log.exception("D9 update failed for proposal %s; run db/reconcile_proposals.py", pid)
