"""Repair D9 (MongoDB ai_proposals) after a failed write that followed a PostgreSQL commit.

PostgreSQL and MongoDB cannot commit together (app/workflow.py), so if a D9 status update fails
after PostgreSQL has committed, the two disagree. This script finds exactly those cases:

  1. complaint ACCEPTED, its accepted_proposal_id document is not ACCEPTED   -> mark it ACCEPTED
  2. complaint UNDER_REVIEW, a PENDING document exists                       -> mark it INVALID
  3. complaint REJECTED, a PENDING or INVALID document exists                -> mark it REJECTED
  Reported only (cannot be repaired from the data):
  4. complaint ACCEPTED but its proposal document is missing from MongoDB
  5. complaint PENDING with a PENDING document (analysis stopped half-way)

Run:  python db/reconcile_proposals.py          (lists what is wrong, changes nothing)
      python db/reconcile_proposals.py --fix    (repairs 1-3)
Env:  DATABASE_URL, MONGO_URL (defaults as in app/config.py)
"""
import os
import sys

import psycopg
from bson import ObjectId
from pymongo import MongoClient

DSN = os.environ.get("DATABASE_URL", "postgresql://grievance_app:app-password@localhost/grievance")
MONGO = os.environ.get("MONGO_URL", "mongodb://grievance_app:app-password@127.0.0.1:27017/grievance")
NOTE = "RECONCILED: status repaired by db/reconcile_proposals.py"


def main(fix):
    d9 = MongoClient(MONGO)[os.environ.get("MONGO_DB", "grievance")].ai_proposals
    with psycopg.connect(DSN, autocommit=True) as conn:
        complaints = conn.execute("SELECT complaint_id, intake_status, accepted_proposal_id FROM complaint "
                                  "ORDER BY complaint_id").fetchall()
    found = repaired = 0
    for cid, status, accepted_id in complaints:
        if status == "ACCEPTED":
            doc = d9.find_one({"_id": ObjectId(accepted_id)})
            if doc is None:
                print(f"complaint {cid}: ACCEPTED but proposal {accepted_id} is missing from MongoDB (report only)")
                found += 1
            elif doc["validation_status"] != "ACCEPTED":
                print(f"complaint {cid}: proposal {accepted_id} is {doc['validation_status']}, should be ACCEPTED")
                found += 1
                if fix:
                    d9.update_one({"_id": doc["_id"]}, {"$set": {"validation_status": "ACCEPTED", "validation_errors": []}})
                    repaired += 1
        elif status == "UNDER_REVIEW":
            for doc in d9.find({"complaint_id": cid, "validation_status": "PENDING"}):
                print(f"complaint {cid}: UNDER_REVIEW but proposal {doc['_id']} is still PENDING, should be INVALID")
                found += 1
                if fix:
                    d9.update_one({"_id": doc["_id"]}, {"$set": {"validation_status": "INVALID", "validation_errors": [NOTE]}})
                    repaired += 1
        elif status == "REJECTED":
            for doc in d9.find({"complaint_id": cid, "validation_status": {"$in": ["PENDING", "INVALID"]}}):
                print(f"complaint {cid}: REJECTED but proposal {doc['_id']} is {doc['validation_status']}, should be REJECTED")
                found += 1
                if fix:
                    d9.update_one({"_id": doc["_id"]}, {"$set": {"validation_status": "REJECTED"}})
                    repaired += 1
        elif status == "PENDING" and d9.count_documents({"complaint_id": cid, "validation_status": "PENDING"}):
            print(f"complaint {cid}: PENDING with a PENDING proposal: analysis stopped half-way (report only)")
            found += 1
    print(f"{found} problem(s) found" + (f", {repaired} repaired" if fix else " (nothing changed; use --fix to repair 1-3)"))


if __name__ == "__main__":
    main("--fix" in sys.argv)
