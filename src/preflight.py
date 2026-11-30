"""Validate the API keys once, up front, and say plainly what each can do.

Nothing here prints. It returns a Preflight the caller renders.

Two keys, because v2 executes runs as well as reading them, and an execute-only key
returns 403 on every read while looking exactly like a 404. A user who is not told that
goes looking for a run that is right there.
"""
import json
import urllib.request

import api                # `api.call` and `api.ApiError` are used in _probe_read
from api import redact   # bare name, because it is called on every error path

VALIDATION_URL = "https://eyes.applitools.com/api/v1/auth/api-key-validation"


class KeyReport:
    def __init__(self, purpose=None, permissions=None, account_id=None,
                 can_read=False, can_execute=None, problem=None, value=None,
                 declared_read=False, validated=None):
        self.purpose = purpose
        self.permissions = permissions or []
        self.account_id = account_id
        self.declared_read = declared_read  # what the key CLAIMS. Summary text only.
        self.can_read = can_read            # what a real read ESTABLISHED. Routing uses this.
        self.can_execute = can_execute   # None means UNKNOWN, never guessed into False
        self.validated = validated       # True ACCEPTED, False REFUSED, None we
                                         # never found out. False is evidence; None is the
                                         # absence of it, and they route differently.
        self.problem = problem
        self.value = value               # held in memory only, never persisted


class Preflight:
    def __init__(self, read=None, execute=None, account_override=None):
        self.read = read
        self.execute = execute
        reports = [r for r in (read, execute) if r is not None]

        # account_override ONLY. No field of the validation response is the accountId
        # (PROBED 2026-09-20: teamId differs and orgId is a UUID), so there is nothing
        # to fall back to. Absent means absent, and the console prompts for it.
        self.account_id = account_override

        self.can_read = any(r.can_read for r in reports)

        if not reports:
            self.problem = ("No API key was supplied. Set APPLITOOLS_API_KEY, or enter one "
                            "when prompted. The key is held in memory only and is never "
                            "written to disk.")
        elif not self.can_read:
            self.problem = next((r.problem for r in reports if r.problem), None) or (
                "None of the supplied keys can read results.")
        else:
            self.problem = None

        # A supplied key the endpoint ESTABLISHED is dead. `problem` may be None, because
        # nothing is blocked when another key works -- but saying only that reads as more
        # settled than it is: one of the two keys the user handed over is dead and is not
        # being used for anything.
        #
        # `validated is False`, never a falsy test: a key whose validation could not be
        # completed is UNKNOWN, is still being routed to, and must not be announced as
        # unused. And this is not conditioned on `problem` being None -- notice is
        # additive information, not an alternative to problem. Suppressing it meant a user
        # told to export a key with 'read' was never told the second key they supplied
        # was dead.
        dead = [f"The {name} key is not being used. {r.problem}"
                for name, r in (("read", read), ("execute", execute))
                if r is not None and r.validated is False]
        self.notice = " ".join(dead) if dead else None

    def key_for(self, need):
        """Route a call to the key that can serve it.

        Read routes to a read-capable key. Execute routes to an execute-capable key if one
        declared the permission, otherwise to whatever key was ACCEPTED -- execute is never
        probed, so refusing a key of unknown capability would grey the launch action on a
        guess.

        The fallback exists for the UNKNOWN case only. A key the endpoint REFUSED is
        evidence, not a guess, so it is skipped: handing back a key that already 401'd, in
        preference to one that validated, is not a cautious default, it is a wrong answer.

        A key whose validation could not be COMPLETED -- the host was down, the machine was
        offline -- is unknown, not refused, so it stays eligible here. Dropping it would
        grey the launch action because of someone else's outage, which is the guess this
        whole module refuses to make.
        """
        if need == "read":
            for r in (self.read, self.execute):
                if r is not None and r.can_read:
                    return r.value
            return None

        for r in (self.execute, self.read):
            if r is not None and r.can_execute:
                return r.value
        for r in (self.execute, self.read):
            if r is not None and r.validated is not False:
                return r.value
        return None


def _validate(key_value):
    """Isolated so tests can replace it without touching the network.

    Note this is the Eyes host, which accepts a header. The Autonomous host does not --
    it takes the key only as the apiKey query parameter, and returns 401 for a header.
    """
    req = urllib.request.Request(VALIDATION_URL, headers={"X-Eyes-Api-Key": key_value})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def _probe_read(key_value, account_override):
    """Establish -- not infer -- whether this key can read.

    RULING: the declared permissions array does NOT decide this.
    Only one key existed in the probe environment, so "an execute-only key reports a
    narrower array" was never observed and must not be routed on. One bounded list
    call is cheap and is the only thing that actually proves a read.

    Returns (can_read, problem). A 401/403/404 is a clean negative; anything else is
    reported as itself rather than being collapsed into "cannot read", because an
    outage must not be presented to the user as a permissions problem.

    The read is attempted WITHOUT waiting for an accountId. An earlier version refused to
    probe until one was supplied, on the inherited assumption that the read could not be
    attempted without it. PROBED against the live endpoint 2026-09-20: `accountId` is inert
    on `plan-executions` -- correct, wrong-but-right-shaped, garbage and omitted all return
    200 with an identical first item, while a bad key returns 401. The KEY scopes the read,
    so a refusal is still detected with no accountId at all. Refusing to probe made a key
    carrying read+write+execute+merge report can_read False in the DEFAULT startup state --
    the accountId is prompted for and never derived -- which greyed every read action on a
    working key, the worse of the two errors by 's own costs-if-wrong.
    """
    params = {"limit": 1}
    if account_override:
        params["accountId"] = account_override
    try:
        # Path carries no leading slash and no /api -- api.BASE already ends in /api.
        # `key_value=` is the parameter added in Step 0; ApiError exposes .code, not .status.
        api.call("plan-executions", params, key_value=key_value)
        return True, None
    except api.ApiError as exc:
        if exc.code in (401, 403, 404):
            return False, None          # caller names the execute-only trap
        return False, f"Read access could not be checked. {redact(exc)}"


def _refused(exc):
    """Did the endpoint REFUSE this key, or did we merely never find out?

    Returns False for a refusal and None for unknown -- the same tri-state, and for the
    same reason, as can_execute. _validate calls urlopen directly, so the caller's
    `except` clause sees URLError (offline, DNS, timeout) and HTTPError on exactly
    the same path as HTTPError. Collapsing those into "refused" asserts a key is dead
    when the server was down: it switches the redaction guard off for a key that is still
    alive, and greys the launch action on an outage. _probe_read already draws this line by
    inspecting .code; this is the same line on the other call.
    """
    return False if getattr(exc, "code", None) in (401, 403) else None


def check_key(key_value, account_override=None):
    # Register BEFORE the first call that can raise, and _validate is that call. This key
    # may have arrived by getpass -- never written to disk, so never in the environment
    # redact reads on its own -- and the hosts echo the request line back in their error
    # bodies. Registering afterwards would leave the one error that carries the key
    # unredacted, which is the whole failure this guards.
    api.register_key(key_value)
    try:
        payload = _validate(key_value)
    except Exception as exc:
        # Build the message FIRST -- it is the one string that can carry this key.
        problem = f"The API key could not be validated. {redact(exc)}"
        validated = _refused(exc)
        if validated is None:
            # We never found out. Say so, because "could not be validated" on its own
            # reads as "your key is bad" when the cause was the network.
            #
            # "eligible", not "offered": key_for("execute") may still route to a
            # DIFFERENT key that validated (declared capability beats no information),
            # so this key is not necessarily the one actually used for anything. The
            # claim this sentence may make is that nothing has ruled it out -- not that
            # it is the key a routing decision picked.
            problem += (" That is a transport failure rather than a refusal: the key has "
                        "not been rejected, and it is still eligible for actions that do "
                        "not need a read.")
        else:
            # Established dead, so stop masking it. A refused key is never sent anywhere
            # again, and a registration that lasts the process lifetime is a liability for
            # a value that came from a prompt: one stray keystroke registers "y", after
            # which redact mangles unrelated output ("Connection reset by peer" ->
            # "Connection reset b<APIKEY> peer"). Unregistering fails CLOSED: this runs
            # only once the endpoint has said the key is dead, never on a maybe.
            api.forget_key(key_value)
        return KeyReport(problem=problem, value=key_value, validated=validated)

    permissions = payload.get("permissions") or []

    # DECLARED, never established. The endpoint reports what the key claims; only a
    # read proves a read. An execute-only key's permissions array was NEVER PROBED
    #, so a missing 'read' is
    # not known to be how an unreadable key announces itself. This informs the
    # summary text and must never decide whether an action is offered.
    declared_read = "read" in permissions

    # ESTABLISHED. One bounded list call is the cheapest thing that actually reads.
    # This -- not the array above -- is what can_read means.
    can_read, problem = _probe_read(key_value, account_override)

    # Tri-state, and stays that way: you cannot test "can I launch" without launching.
    can_execute = True if "execute" in permissions else None

    # Name the execute-only trap only when a read was ACTUALLY refused, and use the
    # declared array to explain it rather than to detect it.
    if not can_read and problem is None:
        problem = (
            "This key could not read results. Its declared permissions are "
            f"{', '.join(permissions) or 'none'}"
            + (f" (purpose: {payload['purpose']})" if payload.get("purpose") else "")
            + ". An execute-only key can start runs but not read them back, and every read "
              "comes back as 403 -- which the tooling surfaces as 404, so it looks like the "
              "run does not exist rather than like a refusal. Export a key whose "
              "permissions include 'read'."
        )

    return KeyReport(purpose=payload.get("purpose"), permissions=permissions,
                     declared_read=declared_read,
                     # NEVER payload["teamId"] -- PROBED 2026-09-20 and they differ on a
                     # correctly configured account. teamId is len-24 mixed, the SAME SHAPE
                     # as an accountId, which is what makes the wrong check read as sound.
                     # No field in this response is the accountId. Prompt; never derive.
                     account_id=account_override,
                     can_read=can_read, can_execute=can_execute,
                     validated=True,
                     problem=problem, value=key_value)


def check(read_key=None, execute_key=None, account_override=None):
    read = check_key(read_key, account_override) if read_key else None
    execute = check_key(execute_key, account_override) if execute_key else None
    return Preflight(read=read, execute=execute, account_override=account_override)
