"""What a connected Codex session does with one publish handoff.

The trusted host (`publisher.py`) hands this session a request that `workflow.py publish`
cleared and authorized for one exact action. The session is separate from the worker that
wrote the patch and reads nothing from it. With its official GitHub connector it rechecks the
authorized revisions, creates the PR once and reconciles the result. If the connector is
unavailable or the outcome is uncertain, it reports the request as pending and never writes
again; `workflow.py publish` reconciles against GitHub before any new authorization.

UNVERIFIED: the binding of `Connector` to Codex's official GitHub connector has not been
confirmed. OpenAI documents Codex's GitHub integrations for PR review and the Codex GitHub
Action, not for creating a given PR on request with verifiable attribution. Each method below
names the one connector operation it stands for.
"""

from datetime import datetime, timezone
import json
import os
from pathlib import Path


REQUEST_FIELDS = {"repository", "title", "head", "base", "body", "maintainer_can_modify"}
GRANT_FIELDS = {"case", "identity", "fork", "branch", "base_sha", "head_sha", "nonce", "expires_at"}
HANDOFF_FIELDS = {"status", "upstream", "case", "request", "authorization"}
UNAVAILABLE = "The GitHub connector is unavailable; nothing was submitted and the request stays pending"
UNCERTAIN = "The outcome is uncertain; the request stays pending until workflow.py publish reconciles it"


class Connector:
    """The official GitHub connector, as this session calls it. Every method may raise."""

    def login(self):
        """The GitHub login the connector acts as."""
        raise NotImplementedError

    def ref(self, repository, branch):
        """The commit SHA a branch points at, or None if it does not exist."""
        raise NotImplementedError

    def find_pulls(self, repository, head):
        """Pull requests in any state from `owner:branch`, each with `number` and `user.login`."""
        raise NotImplementedError

    def create_pull(self, repository, payload):
        """Create one pull request and return it, with `number` and `user.login`."""
        raise NotImplementedError


def check_handoff(handoff, now):
    """Refuse anything that is not exactly the gate's handoff for one unexpired action."""
    if not isinstance(handoff, dict) or set(handoff) != HANDOFF_FIELDS or handoff["status"] != "handoff":
        return "The handoff is malformed"
    request, grant = handoff["request"], handoff["authorization"]
    if (not isinstance(request, dict) or set(request) != REQUEST_FIELDS
            or not isinstance(grant, dict) or set(grant) != GRANT_FIELDS
            or request["repository"] != handoff["upstream"] or grant["case"] != handoff["case"]
            or handoff["case"].rpartition("#")[0] != handoff["upstream"]
            or request["head"] != f'{grant["identity"]}:{grant["branch"]}'
            or request["maintainer_can_modify"] is not False):
        return "The handoff is malformed"
    try:
        expires = datetime.fromisoformat(grant["expires_at"])
    except (TypeError, ValueError):
        return "The handoff is malformed"
    if expires.tzinfo is None or now >= expires:
        return "The authorization expired; nothing was submitted"
    return None


def pull(row):
    number = row.get("number") if isinstance(row, dict) else None
    login = ((row.get("user") or {}).get("login")) if isinstance(row, dict) else None
    if type(number) is not int or number < 1 or not isinstance(login, str):
        return None
    return {"number": number, "published_by": login}


def publish(handoff, connector, now=None, resumed=False):
    """Run one handoff. `resumed` means an earlier run may already have called create."""
    now = now or datetime.now(timezone.utc)
    problem = check_handoff(handoff, now)
    if problem:
        return {"status": "refused", "reason": problem}
    request, grant = handoff["request"], handoff["authorization"]
    repository = request["repository"]
    try:
        login = connector.login()
        head = connector.ref(grant["fork"], grant["branch"])
        base = connector.ref(repository, request["base"])
        existing = connector.find_pulls(repository, request["head"])
    except Exception:
        return {"status": "pending", "reason": UNAVAILABLE}
    if not isinstance(login, str) or login.casefold() != grant["identity"].casefold():
        return {"status": "refused", "reason": "The connector acts as a different identity than the one authorized"}
    if existing:
        found = pull(existing[0])
        return {"status": "exists", **found} if found else {"status": "pending", "reason": UNCERTAIN}
    if resumed:
        # An earlier run started the write and GitHub does not show the PR yet. Never write again.
        return {"status": "pending", "reason": UNCERTAIN}
    if head != grant["head_sha"]:
        return {"status": "refused", "reason": "The fork branch no longer holds the authorized head; nothing was submitted"}
    if base != grant["base_sha"]:
        return {"status": "refused", "reason": "The upstream base moved since verification; nothing was submitted"}
    payload = {key: request[key] for key in ("title", "head", "base", "body", "maintainer_can_modify")}
    try:
        created = pull(connector.create_pull(repository, payload))
    except Exception:
        created = None
    if created:
        return {"status": "created", **created}
    # The reply was lost or unclear. Reconcile against GitHub; never call create a second time.
    try:
        existing = connector.find_pulls(repository, request["head"])
    except Exception:
        return {"status": "pending", "reason": UNCERTAIN}
    found = pull(existing[0]) if existing else None
    return {"status": "created", **found} if found else {"status": "pending", "reason": UNCERTAIN}


def serve(drop, connector, now=None):
    """Answer every handoff in a `publisher.DirectoryLink` drop that has no result yet, once each."""
    drop = Path(drop)
    results = drop / "results"
    results.mkdir(mode=0o700, exist_ok=True)
    answered = []
    for path in sorted((drop / "handoffs").glob("*.json")):
        nonce = path.stem
        if (results / f"{nonce}.json").exists():
            continue
        started = results / f"{nonce}.started"
        resumed = started.exists()
        # Mark the attempt before any write, so a crash mid-call can never lead to a second create.
        started.touch(mode=0o600)
        try:
            handoff = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            handoff = None
        if not isinstance(handoff, dict) or (handoff.get("authorization") or {}).get("nonce") != nonce:
            result = {"status": "refused", "reason": "The handoff is malformed"}
        else:
            result = publish(handoff, connector, now, resumed)
        descriptor = os.open(results / f"{nonce}.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(result, stream)
        answered.append((nonce, result))
    return answered
