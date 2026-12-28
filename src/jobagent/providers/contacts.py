"""Bounded, read-only people searches. No user profile, messaging or arbitrary URLs."""

import os
import re
import time

import httpx

from jobagent.db import connect_db
from jobagent.privacy import contact_data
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


def limit(operation):
    """Local settings can only reduce the previous per-UTC-day caps."""
    maximum = LIMITS[operation]
    try:
        return max(0, min(maximum, int(os.getenv("JOBAGENT_CONTACT_" + operation.upper(), maximum))))
    except ValueError:
        return 0


def _reserve(path, day, operation):
    cap = limit(operation)
    if not cap:
        raise Unavailable("daily limit")
    with connect_db(path) as db:
        db.execute("BEGIN IMMEDIATE")
        if operation == "exa":
            # Optional smaller share of an independently checked monthly allowance.
            used = db.execute("SELECT coalesce(sum(calls),0) FROM contact_usage "
                              "WHERE operation='exa' AND substr(day,1,7)=?", (day[:7],)).fetchone()[0]
            monthly = os.getenv("JOBAGENT_EXA_MONTHLY_SEARCHES", "93")
            if not re.fullmatch(r"[0-9]{1,3}", monthly) or used >= min(93, int(monthly)):
                raise Unavailable("monthly limit")
        changed = db.execute("""
            INSERT INTO contact_usage VALUES (?, ?, 1)
            ON CONFLICT(day, operation) DO UPDATE SET calls=calls+1 WHERE calls < ?
        """, (day, operation, cap)).rowcount
        if not changed:
            raise Unavailable("daily limit")


def _free(price):
    """Accept documented numeric and catalog Money encodings, never infer a currency."""
    if not isinstance(price, dict) or price.get("type") not in ("PER_RESULT", "PER_CALL", "FREE"):
        return False
    if price.keys() - {"type", "amount", "currency", "flatFee", "notes"} or price.get("notes"):
        return False
    if price.get("currency", "USD") != "USD":
        return False

    def zero(amount):
        if isinstance(amount, dict):
            if set(amount) != {"value", "currency"} or amount["currency"] != "USD":
                return False
            amount = amount["value"]
        elif price.get("currency") != "USD":
            return False
        return type(amount) in (int, float) and amount == 0

    return zero(price.get("amount")) and (price.get("flatFee") is None or zero(price["flatFee"]))


def _priced(item):
    return (_free(item.get("price")) and not any(
        re.search(r"fee|surcharge|additional.?cost|minimum.?charge|pricing", key, re.I)
        and item[key] is not None for key in item if key != "price"))


def _error(status):
    reason = {401: "authentication failure", 403: "authentication failure", 402: "credits unavailable",
              429: "provider rate limit"}.get(status, "provider failure")
    return f"HTTP {status} {reason}"


def _params(contract, company, topic, url):
    """Adapt field spelling and scalar/list fields, rejecting unknown required input."""
    if "properties" in contract:
        contract = {"body": contract}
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
        self._batch = {}
        self.manual = False
        self.replacement = False

    def _request(self, operation, path, body, *, timeout=6):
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
                                       json=body, follow_redirects=False, timeout=timeout)
        if response.status_code not in (200, 202):
            error = _error(response.status_code)
            if response.status_code in (401, 402, 403, 429):
                self.disabled[name] = error
            raise Unavailable(error)
        result = response.json()
        if not isinstance(result, dict):
            raise Unavailable("unsupported provider schema")
        return result

    def exa(self, company, topic):
        if self.replacement:
            raise Unavailable("replacement search disabled")
        if self.manual:
            raise Unavailable("manual search disabled")
        response = self._request("exa", "/search", {
            "query": f"People currently working at {company} on {topic}, including practitioners, leads and specialist recruiters",
            "type": "lite", "category": "people", "numResults": 8,
        })
        if not isinstance(response.get("results"), list):
            raise Unavailable("unsupported provider schema")
        return response["results"]

    def _contract(self, endpoint):
        if endpoint not in (SEARCH, PROFILE, EMAIL):
            raise Unavailable("unsupported endpoint")
        if self.catalog is None:
            results = self._request("catalog", "/discover", {
                "query": "free linkedin people search profile work email enrich", "limit": 40,
            })["results"]
            if not isinstance(results, list):
                raise Unavailable("unsupported provider schema")
            self.catalog = {}
            for key in (SEARCH, PROFILE, EMAIL):
                matches = [r for r in results if isinstance(r, dict) and r.get("endpoint") == key
                           and r.get("provider") == "sft"]
                if matches and all(_priced(r) for r in matches):
                    self.catalog[key] = "sft"
        if endpoint not in self.catalog:
            raise Unavailable("free endpoint unavailable")
        if endpoint not in self.contracts:
            target = {"provider": self.catalog[endpoint], "endpoint": endpoint}
            details = self._request("inspect", "/inspect", target)
            if any(details.get(k) != v for k, v in target.items()) or not _priced(details):
                raise Unavailable("free price unconfirmed")
            schema = details.get("input") or details.get("inputSchema")
            if not isinstance(schema, dict):
                raise Unavailable("unsupported provider schema")
            self.contracts[endpoint] = target, schema
        return self.contracts[endpoint]

    def monid(self, endpoint, *, company="", topic="", url=""):
        target, contract = self._contract(endpoint)
        operation = {SEARCH: "search", PROFILE: "profile", EMAIL: "email"}[endpoint]
        params = _params(contract, company, topic, url)
        timeout = 60 if endpoint == EMAIL else 20
        result = self._request(operation, "/run", {**target, "input": params}, timeout=timeout)
        for _ in range(2):
            if result.get("status") not in ("QUEUED", "PENDING", "RUNNING", "PROCESSING", "ACCEPTED"):
                break
            run = result.get("runId")
            if not isinstance(run, str) or not re.fullmatch("[A-Za-z0-9_-]{1,120}", run):
                break
            time.sleep(1)
            result = self._request("poll", "/runs/" + run, None, timeout=timeout)
        if result.get("status") != "COMPLETED" or any(result.get(k, v) != v for k, v in target.items()):
            raise Unavailable("incomplete response")
        if "price" in result and not _priced(result):
            self.disabled["Monid"] = "free price unconfirmed"
            raise Unavailable("free price unconfirmed")
        status = (result.get("providerResponse") or {}).get("httpStatus", 200)
        if type(status) is not int:
            raise Unavailable("unsupported provider schema")
        if status == 404:
            return []
        if status != 200:
            if status in (401, 402, 403, 429):
                self.disabled["Monid"] = _error(status)
            raise Unavailable(_error(status))
        return result["output"]

    def read(self, operation, *args, **kwargs):
        name = "Exa" if operation == "exa" else "Monid"
        if name not in configured() or (name == "Exa" and self.replacement):
            return []
        label = "Exa" if name == "Exa" else "Monid " + {SEARCH: "search", PROFILE: "profile", EMAIL: "email"}[operation]
        try:
            key = operation, args, tuple(sorted(kwargs.items()))
            if key not in self._batch:
                result = self.exa(*args) if name == "Exa" else self.monid(operation, **kwargs)
                self._batch[key] = contact_data(result)
            return self._batch[key]
        except Unavailable as exc:
            self.notes.append(f"{label} {exc}")
        except httpx.HTTPError:
            self.notes.append(f"{label} network failure")
        except (KeyError, AttributeError, ValueError, TypeError, IndexError, RecursionError):
            self.notes.append(f"{label} unsupported provider schema")
        return []

def contract_report(path, *, client=None, clock=None):
    """Optional operator check. No /run, people data, Exa requests or raw provider text."""
    from contextlib import nullcontext
    from datetime import UTC, datetime

    yield "Exa · remaining free allowance unknown · no request made"
    if "Monid" not in configured():
        yield "Monid · not configured"
        return
    with (nullcontext(client) if client else httpx.Client(trust_env=False)) as http:
        directory = Directory(path, http, clock or (lambda: datetime.now(UTC)))
        for label, endpoint in (("search", SEARCH), ("profile", PROFILE), ("email", EMAIL)):
            try:
                _, schema = directory._contract(endpoint)
                # Validate the input mapping without executing a tool or sending a profile.
                _params(schema, "Example", "analytics", "" if endpoint == SEARCH else "https://example.org/person")
                status = "zero USD confirmed · supported input"
            except Unavailable as error:
                status = str(error)
            except httpx.HTTPError:
                status = "network failure"
            except (KeyError, AttributeError, ValueError, IndexError, TypeError, RecursionError):
                status = "unsupported provider schema"
            yield f"Monid {label} · {status}"
