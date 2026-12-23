"""Contact fields accepted from a person record or the owner's card form."""

import re

from jobagent.pipeline.professional import profile
from jobagent.privacy import PHONE


def email(value):
    if not isinstance(value, str) or PHONE.search(value) or len(value) > 254 or value.count("@") != 1:
        return ""
    local, domain = value.split("@")
    if (not 1 <= len(local) <= 64 or local.startswith(".") or local.endswith(".") or ".." in local
            or not re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+", local)
            or not re.fullmatch(r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}", domain)):
        return ""
    return value


def handle(value):
    if not isinstance(value, str):
        return ""
    match = re.fullmatch(r"(?:@?([a-z0-9_]{1,15})|https?://(?:www\.)?(?:x|twitter)\.com/"
                         r"([a-z0-9_]{1,15})/?)", value.strip(), re.I | re.ASCII)
    if not match or PHONE.search(value):
        return ""
    name = match[1] or match[2]
    if name.lower() in {"i", "home", "explore", "notifications", "messages", "search", "settings",
                        "login", "logout", "signup", "share", "intent", "compose", "hashtag", "privacy", "tos"}:
        return ""
    return name


def handles(row, url):
    """Even a single enrichment result needs its own explicit LinkedIn identity."""
    if not url.startswith("https://www.linkedin.com/in/") or profile(row) != url:
        return set()
    records = [row]
    entities = row.get("entities")
    if isinstance(entities, list) and len(entities) == 1 and isinstance(entities[0], dict):
        person = entities[0].get("properties")
        if entities[0].get("type") == "person" and isinstance(person, dict):
            records.append(person)
    found = set()
    for record in records:
        for key, value in record.items():
            field = key.lower().replace("_", "")
            if field in {"linkedin", "linkedinurl", "linkedinprofileurl", "profileurl", "url"}:
                if profile({"url": value}) != url:
                    return set()
            if field in {"twitter", "x", "twitterurl", "xurl", "twitterhandle", "xhandle",
                         "twitterusername", "xusername", "twitterprofileurl", "xprofileurl"}:
                if name := handle(value):
                    found.add(name)
    return found
