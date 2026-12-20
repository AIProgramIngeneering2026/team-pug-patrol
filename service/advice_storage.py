"""Persistent proposals and immutable operator decisions."""
import json
from uuid import UUID, uuid4

from core.errors import CoreError, InvalidInput

from .storage import now


class AdviceNotFound(CoreError):
    code = "ADVICE_NOT_FOUND"
    http_status = 404


class AdviceDecisionConflict(CoreError):
    code = "ADVICE_DECISION_CONFLICT"
    http_status = 409


class AdviceRepository:
    def __init__(self, db):
        self.db = db

    def find(self, job_id):
        row = self.db.execute(
            """SELECT a.id, a.job_id, a.proposal, a.created_at, d.choice, d.comment, d.decided_at
               FROM job_advice AS a LEFT JOIN advice_decisions AS d ON d.advice_id = a.id
               WHERE a.job_id = ?""", (job_id,),
        ).fetchone()
        if row is None:
            return None
        decision = None
        if row["choice"] is not None:
            decision = {"choice": row["choice"], "comment": row["comment"],
                        "decidedAt": row["decided_at"]}
        return {"id": str(UUID(row["id"])), "jobId": str(UUID(row["job_id"])),
                "createdAt": row["created_at"], "status": "decided" if decision else "pending",
                "proposal": json.loads(row["proposal"]), "decision": decision}

    def create(self, job_id, proposal):
        self.db.execute(
            "INSERT INTO job_advice (id, job_id, proposal, created_at) VALUES (?, ?, ?, ?)",
            (uuid4().hex, job_id, json.dumps(proposal), now()),
        )
        return self.find(job_id)

    def decide(self, advice, choice, comment):
        if not comment.strip() or "\x00" in comment:
            raise InvalidInput("comment", "Decision comment must contain text")
        try:
            comment.encode("utf-8")
        except UnicodeEncodeError:
            raise InvalidInput("comment", "Decision comment must be valid UTF-8") from None
        prior = advice["decision"]
        if prior is not None:
            if (prior["choice"], prior["comment"]) != (choice, comment):
                raise AdviceDecisionConflict()
            return advice
        self.db.execute(
            "INSERT INTO advice_decisions (advice_id, choice, comment, decided_at) VALUES (?, ?, ?, ?)",
            (UUID(advice["id"]).hex, choice, comment, now()),
        )
        return self.find(UUID(advice["jobId"]).hex)
