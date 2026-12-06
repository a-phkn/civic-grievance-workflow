"""DFD 4.1 (check codes and confidence against D4) and 4.2 (check structure and cycles).

Pure functions: no database, no network. The model's reply is untrusted input
(OWASP LLM01), so everything it says is checked here in code. Each failure is a
short code stored in D9 `validation_errors`; any failure sends the proposal to
manual review (4.3), a clean pass goes on to 4.4.
"""


def check_codes_and_confidence(proposal, vocabulary, min_confidence):
    """4.1. `vocabulary` is a set of (agency_name, task_code) pairs read from D3/D4."""
    errors = []
    tasks = proposal.get("proposed_tasks", [])
    if not tasks:
        errors.append("EMPTY_PROPOSAL")
    labels = [t.get("label") for t in tasks]
    if len(set(labels)) != len(labels) or any(not isinstance(x, str) or not x for x in labels):
        errors.append("DUPLICATE_OR_BAD_LABEL")
    for t in tasks:
        if (t.get("agency"), t.get("task_code")) not in vocabulary:
            errors.append(f"UNKNOWN_TASK_TYPE:{t.get('agency')}/{t.get('task_code')}")
        c = t.get("confidence")
        if isinstance(c, bool) or not isinstance(c, (int, float)) or not 0 <= c <= 1:
            errors.append(f"BAD_CONFIDENCE:{t.get('label')}")
        elif c < min_confidence:
            errors.append(f"LOW_CONFIDENCE:{t.get('label')}")
    return errors


def check_structure(proposal):
    """4.2. Dependencies refer to proposed labels, none points at itself or repeats, no cycle."""
    errors = []
    labels = {t.get("label") for t in proposal.get("proposed_tasks", [])}
    seen, edges = set(), []
    for d in proposal.get("proposed_dependencies", []):
        b, a = d.get("before"), d.get("after")
        if b not in labels or a not in labels:
            errors.append(f"UNKNOWN_LABEL:{b}->{a}")
        elif b == a:
            errors.append(f"SELF_DEPENDENCY:{b}")
        elif (b, a) in seen:
            errors.append(f"DUPLICATE_DEPENDENCY:{b}->{a}")
        else:
            seen.add((b, a))
            edges.append((b, a))
    if not errors and _has_cycle(labels, edges):
        errors.append("CYCLE")
    return errors


def _has_cycle(labels, edges):
    """Topological sort (Kahn): if some task can never be placed, there is a cycle."""
    waiting = {x: 0 for x in labels}
    for _, a in edges:
        waiting[a] += 1
    ready = [x for x, n in waiting.items() if n == 0]
    placed = 0
    while ready:
        x = ready.pop()
        placed += 1
        for b, a in edges:
            if b == x:
                waiting[a] -= 1
                if waiting[a] == 0:
                    ready.append(a)
    return placed != len(labels)


def well_formed(proposal):
    """The model may return the wrong shape (structured output is not a guarantee).
    Tasks and dependencies must be lists of objects, or later checks cannot even read them."""
    if not all(isinstance(proposal.get(k), list) and all(isinstance(x, dict) for x in proposal[k])
               for k in ("proposed_tasks", "proposed_dependencies")):
        return False
    # Text is required where the later checks put values in sets (a list there would crash them).
    texts = [t.get(f) for t in proposal["proposed_tasks"] for f in ("label", "agency", "task_code")]
    texts += [d.get(f) for d in proposal["proposed_dependencies"] for f in ("before", "after")]
    return all(isinstance(x, str) for x in texts)


def validate(proposal, vocabulary, min_confidence):
    """4.1 then 4.2. Returns the list of error codes (empty = valid)."""
    if not well_formed(proposal):
        return ["MALFORMED"]
    errors = check_codes_and_confidence(proposal, vocabulary, min_confidence)
    return errors + check_structure(proposal)
