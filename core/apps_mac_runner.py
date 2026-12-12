"""One-shot Mac authorization client for the isolated trial."""
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from urllib.request import Request, build_opener, HTTPRedirectHandler


def source_test_evidence(platform, source_sha, result):
    """Format a validated source-bound trial without asserting a device test."""
    return {"platform": platform, "build_fingerprint": source_sha,
            "passed": result["status"] == "passed", "real_device_confirmed": False}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class TrialRunner:
    def __init__(self, origin, token, database):
        self.origin = origin.rstrip("/")
        self.token = token
        self.database = database
        self.http = build_opener(NoRedirect())
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS consumed (request TEXT PRIMARY KEY)")

    def post(self, action, body):
        req = Request(
            f"{self.origin}/v1/mac-test/{action}",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.token}"},
            method="POST",
        )
        with self.http.open(req, timeout=10) as response:
            data = response.read(16385)
            if len(data) > 16384:
                raise ValueError("oversized response")
            return json.loads(data) if data else {}

    def request(self, app, request_id, expires, *, source=None, company=False):
        payload = {"app": app, "request": str(request_id), "expiresAt": expires.isoformat()}
        if source:
            payload.update(source)
        if company and not source:
            raise ValueError("company requests require a source binding")
        reply = self.post("request", payload)

        if reply.get("request") != str(request_id):
            raise ValueError("unexpected request confirmation")
        if source and reply.get("sourceSha256") != source["sourceSha256"]:
            raise ValueError("approval service did not bind the source")
        return reply

    def require_source_approval(self):
        if self.post("request", {"sourceApproval": True}).get("sourceApproval") != 1:
            raise ValueError("approval service cannot display and bind a source bundle")

    def claim(self, app, request_id, expires, check_idle, execute, record=None, *, source_sha=None, scope=None):
        # The server owns expiry: an explicit hold survives the original deadline.
        with closing(sqlite3.connect(self.database)) as db:
            if db.execute("SELECT 1 FROM consumed WHERE request=?", (str(request_id),)).fetchone():
                return "consumed"
        idle = check_idle()
        if type(idle) is not bool:
            raise ValueError("idle check must return a boolean")
        payload = {"app": app, "request": str(request_id), "idle": idle if source_sha is None else False}
        if source_sha is not None:
            payload["sourceSha256"] = source_sha
        if scope:
            payload["missionScope"] = scope
        reply = self.post("claim", payload)
        decision = reply.get("decision")
        if decision != "run":
            return decision if decision in ("hold", "wait", "expired", "consumed") else "invalid"
        if reply.get("request") != str(request_id):
            return "invalid"
        if source_sha is not None and (reply.get("sourceSha256") != source_sha
                                       or reply.get("authorization") != ("mission" if scope else "discord")):
            return "invalid"
        try:
            valid_until = datetime.fromisoformat(reply["expiresAt"].replace("Z", "+00:00"))
            if source_sha is not None and datetime.fromisoformat(reply["approvedAt"]).tzinfo is None:
                return "invalid"
        except (KeyError, ValueError, TypeError, AttributeError):
            return "invalid"
        if valid_until.tzinfo is None or datetime.now(timezone.utc) >= valid_until:
            return "invalid"
        with closing(sqlite3.connect(self.database)) as db, db:
            inserted = db.execute("INSERT OR IGNORE INTO consumed VALUES (?)", (str(request_id),)).rowcount
        if not inserted:
            return "consumed"
        if record:
            authorization = reply.get("authorization")
            if authorization not in ("discord", "idle", "mission"):
                authorization = "unspecified"
            approved = None
            if authorization in ("discord", "mission") and isinstance(reply.get("approvedAt"), str):
                try:
                    stamp = datetime.fromisoformat(reply["approvedAt"].replace("Z", "+00:00"))
                    if stamp.tzinfo is not None:
                        approved = stamp.astimezone(timezone.utc).isoformat()
                except ValueError:
                    pass
            record({"request": str(request_id), "authorization": authorization, "approved_at": approved, **({"expires_at": valid_until} if scope else {})})
        execute()
        return "run"
