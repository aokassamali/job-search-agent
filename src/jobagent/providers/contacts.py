"""Bounded, read-only people searches. No user profile, messaging or arbitrary URLs."""

import os
import re
import time

import httpx

from jobagent.db import connect_db
from jobagent.sources.common import USER_AGENT


SEARCH = "/free/linkedin/search"
PROFILE = "/free/linkedin/enrich"
EMAIL = "/free/people/enrich"
LIMITS = {"exa": 3, "catalog": 5, "inspect": 12, "search": 3, "profile": 6, "email": 3, "poll": 12}
_KEYS = {"Monid": "MONID_API_KEY", "Exa": "EXA_API_KEY"}


def configured():
    return [provider for provider, key in _KEYS.items() if os.getenv(key, "").strip()]


class Unavailable(Exception):
    """Only fixed diagnostic messages, never provider text or credentials."""


def _reserve(path, day, operation):
    with connect_db(path) as db:
        changed = db.execute("""
            INSERT INTO contact_usage VALUES (?, ?, 1)
            ON CONFLICT(day, operation) DO UPDATE SET calls=calls+1 WHERE calls < ?
        """, (day, operation, LIMITS[operation])).rowcount
        if not changed:
            raise Unavailable("daily limit")


def _zero(amount):
    return (isinstance(amount, dict) and amount.get("currency") == "USD"
            and type(amount.get("value")) in (float, int) and amount["value"] == 0)


def _free(price):
    return (isinstance(price, dict) and price.get("type") in ("PER_RESULT", "PER_CALL", "FREE")
            and _zero(price.get("amount")) and (price.get("flatFee") is None or _zero(price["flatFee"])))


def _params(contract, company, topic, url):
    """Adapt field spelling and scalar/list fields, rejecting unknown required input."""
    values, required = {}, set()
    for section in ("body", "queryParams", "pathParams"):
        schema = contract.get(section) or {}
        required.update(schema.get("required") or [])
        for key, spec in schema.get("properties", {}).items():
            field = key.replace("_", "").lower()
            if url and field in {"url", "profile", "profileurl", "linkedin", "linkedinurl", "linkedinprofileurl"}:
                value = url
            elif not url and field in {"company", "companies", "companyname", "currentcompany"}:
                value = company
            elif not url and field in {"title", "jobtitle", "titles"}:
                value = topic
            elif not url and field in {"query", "keywords", "keyword", "q", "search"}:
                value = f"{topic} {company}"
            elif field in {"limit", "count", "pagesize", "maxresults"}:
                value = 1 if url else 10
            elif field == "page":
                value = 1
            else:
                continue
            values[key] = [value] if spec.get("type") == "array" else value
    # SFT supports all three filters simultaneously. Do not require both
    # company and title to appear again as literal keywords in the profile.
    if "company" in values and "title" in values and "keywords" not in required:
        values.pop("keywords", None)
    flat = " ".join(str(v) for v in values.values())
    if required - values.keys() or (url and url not in flat) or (not url and (topic not in flat or company not in flat)):
        raise Unavailable("unsupported input schema")
    return values


class Directory:
    def __init__(self, db_path, client, clock):
        self.db_path, self.client, self.clock = db_path, client, clock
        self.catalog = None
        self.contracts = {}
        self.disabled = {}
        self.notes = []

    def _request(self, operation, path, body):
        exa = operation == "exa"
        name = "Exa" if exa else "Monid"
        if name in self.disabled:
            raise Unavailable(self.disabled[name])
        token = os.environ[_KEYS[name]].strip()
        host = "https://api.exa.ai" if exa else "https://api.monid.ai/v1"
        headers = {"x-api-key": token} if exa else {"Authorization": "Bearer " + token}
        headers["User-Agent"] = USER_AGENT
        _reserve(self.db_path, self.clock().date().isoformat(), operation)
        response = self.client.request("GET" if body is None else "POST", host + path, headers=headers,
                                       json=body, follow_redirects=False, timeout=6)
        if response.status_code not in (200, 202):
            error = f"HTTP {response.status_code}"
            if response.status_code in (401, 402, 403, 429):
                self.disabled[name] = error
            raise Unavailable(error)
        result = response.json()
        if not isinstance(result, dict):
            raise Unavailable("unexpected response")
        return result

    def exa(self, company, topic):
        return self._request("exa", "/search", {
            "query": f"Managers, team leads and recruiters in {topic} currently working at {company}",
            "type": "lite", "category": "people", "numResults": 8,
        })["results"]

    def _contract(self, endpoint):
        if endpoint not in (SEARCH, PROFILE, EMAIL):
            raise Unavailable("unsupported endpoint")
        if self.catalog is None:
            results = self._request("catalog", "/discover", {
                "query": "free linkedin people search profile work email enrich", "limit": 40,
            })["results"]
            self.catalog = {r["endpoint"]: r["provider"] for r in results
                            if (r.get("endpoint") == EMAIL or (r.get("provider") == "sft"
                                and r.get("endpoint") in (SEARCH, PROFILE))) and _free(r.get("price"))}
        if endpoint not in self.catalog:
            raise Unavailable("free endpoint unavailable")
        if endpoint not in self.contracts:
            target = {"provider": self.catalog[endpoint], "endpoint": endpoint}
            details = self._request("inspect", "/inspect", target)
            if any(details.get(k) != v for k, v in target.items()) or not _free(details.get("price")):
                raise Unavailable("free price unconfirmed")
            self.contracts[endpoint] = target, details["input"]
        return self.contracts[endpoint]

    def monid(self, endpoint, *, company="", topic="", url=""):
        target, contract = self._contract(endpoint)
        operation = {SEARCH: "search", PROFILE: "profile", EMAIL: "email"}[endpoint]
        params = _params(contract, company, topic, url)
        result = self._request(operation, "/run", {**target, "input": params})
        for _ in range(2):
            if result.get("status") not in ("QUEUED", "PENDING", "RUNNING", "PROCESSING", "ACCEPTED"):
                break
            run = result.get("runId")
            if not isinstance(run, str) or not re.fullmatch("[A-Za-z0-9_-]{1,120}", run):
                break
            time.sleep(1)
            result = self._request("poll", "/runs/" + run, None)
        if result.get("status") != "COMPLETED" or any(result.get(k, v) != v for k, v in target.items()):
            raise Unavailable("incomplete response")
        return result["output"]

    def read(self, operation, *args, **kwargs):
        name = "Exa" if operation == "exa" else "Monid"
        if name not in configured():
            return []
        label = "Exa" if name == "Exa" else "Monid " + {SEARCH: "search", PROFILE: "profile", EMAIL: "email"}[operation]
        try:
            return self.exa(*args) if name == "Exa" else self.monid(operation, **kwargs)
        except Unavailable as exc:
            self.notes.append(f"{label} {exc}")
        except (httpx.HTTPError, KeyError, AttributeError, ValueError, TypeError):
            self.notes.append(f"{label} request or schema error")
        return []
