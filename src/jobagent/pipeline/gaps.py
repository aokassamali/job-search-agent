"""Public posting evidence for audits and separate stretch cards."""

import json
import re
from textwrap import shorten

from jobagent.pipeline.descriptions import everyday_tools
from jobagent.pipeline.qualifications import obsolete_ownership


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
        flags = {f"{c.get('type')} {c.get('gap')}" for c in finished_gaps(assessment)}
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


def finished_gaps(assessment):
    """Neither a scoring limit nor a retrieval hint is a completed check."""
    version = assessment.get("criteria_version", 1)
    return [c for c in assessment.get("checks", [])
            if c.get("support") in ("partial", "missing") and c.get("gap") in GAPS
            and not obsolete_ownership(c, version) and not everyday_tools(c.get("requirement") or "")]


def unfinished_check(check):
    return check.get("support") == "unverified" and not everyday_tools(check.get("requirement") or "")


def posting_quote(text, body):
    line = " ".join(text.split()) if isinstance(text, str) else ""
    return line if line and line in body else ""


def brief_requirement(line, width=140):
    """Keep a contiguous quote. Prefer a clause boundary to a mid-clause cut."""
    if len(line) <= width:
        return line
    for pattern in (r"[,;:] | (?:including|such as|[–—]) ", r" and "):
        breaks = [m.start() for m in re.finditer(pattern, line[:width])]
        if breaks and breaks[-1] >= width // 4:
            return line[:breaks[-1]] + "…"
    return public_text(line, width)


def warnings(assessment, body):
    seen = set()
    for check in sorted(finished_gaps(assessment), key=lambda c: c.get("priority", c.get("type") != "required")):
        line = posting_quote(check.get("requirement"), body)
        if line and line not in seen:
            seen.add(line)
            yield line, check
            if len(seen) == 3:
                return


def gap_description(row):
    """Use only confirmed gaps and public posting text on Discord and in reports."""
    for line, check in warnings(json.loads(row["assessment"]), " ".join(row["raw_text"].split())):
        return f"{GAPS[check['gap']]} not fully documented · “{public_text(brief_requirement(line))}”"
    return None
