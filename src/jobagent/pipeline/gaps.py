"""Public posting evidence for audits and separate stretch cards."""

import json
from textwrap import shorten

from jobagent.pipeline.qualifications import misattributed_ownership


GAPS = {
    "tenure": "Years of relevant experience",
    "tool": "Tool experience",
    "scope": "Comparable scope of work",
    "ownership": "Direct responsibility",
    "method": "Experience with this method",
    "credential": "Education or credentials",
    "other": "Experience with this work",
}
_LIMITS = {"credential", "total tenure", "specialist tenure", "ownership",
           "uncovered requirement", "operating scope"} | {
    f"{kind} {gap}" for kind in ("duty", "required") for gap in GAPS
}


def fit_limits(assessment):
    """Only report recognized categories. Older assessments contain no explicit limit list."""
    parts = assessment.get("components", {})
    labels = {label for label in parts.get("limits", []) if label in _LIMITS}
    if assessment.get("criteria_version") == 3 and parts.get("decision") in {"limited", "incomplete", "unresolved"}:
        flags = {f"{c.get('type')} {c.get('gap')}" for c in assessment.get("checks", [])}
        return {f"v3 flagged {label}" for label in flags & _LIMITS} or {"unspecified v3 limit"}
    if not labels and parts.get("decision") == "limited":
        return {"unspecified limit"}
    if parts.get("decision") == "incomplete":
        return {"insufficient verified evidence"}
    if parts.get("decision") == "unresolved":
        return {"unresolved gaps"}
    return labels


def public_text(text, limit=200):
    return shorten("".join(c if c.isprintable() else " " for c in text), width=limit, placeholder="…")


def gap_description(row):
    """Describe a near miss using only the posting, known labels and numeric coverage."""
    data = json.loads(row["assessment"])
    if misattributed_ownership(data):
        return None
    body = " ".join(row["raw_text"].split())
    flags = [c for c in data.get("checks", []) if c.get("gap") in GAPS]
    for check in sorted(flags, key=lambda c: c.get("type") != "required"):
        line = " ".join(check.get("requirement", "").split())
        if line and line in body:
            return f"{GAPS[check['gap']]} not fully documented · “{public_text(line)}”"
    parts = data.get("components", {})
    if limits := fit_limits(data) - {"unspecified limit", "unspecified v3 limit", "unresolved gaps"}:
        return "Fit limit · " + ", ".join(sorted(limits))
    if type(parts.get("matched")) is int and type(parts.get("targets")) is int and 0 <= parts["matched"] < parts["targets"]:
        return f"Documented skill groups · {parts['matched']}/{parts['targets']}"
    return None
