"""P0 helpers: canonical artifact digest and approval binding."""
import hashlib
import json

def digest(value):
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()

def approval_matches(approval, artifact, kind):
    return (isinstance(approval, dict)
            and kind in ("script", "preview", "timeline", "editing")
            and approval.get("kind") == kind
            and approval.get("decision") == "approved"
            and isinstance(approval.get("reviewer"), str)
            and bool(approval["reviewer"].strip())
            and approval.get("artifact_sha256") == digest(artifact))
