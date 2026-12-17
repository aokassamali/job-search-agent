"""A small, read-only client for Next Play's JSON Streamable HTTP endpoint."""

import json
import re
import time

from jobagent.db import connect_db
from jobagent.sources.common import BoardFetchError, retry_after_timestamp
from jobagent.sources.nextplay_auth import LOGIN, RESOURCE, access_token, suspend

PAGE_SIZE = 20
MAX_OFFSET = 200
MAX_SEARCHES = 4
MAX_DETAILS = 12
MAX_REQUESTS = 24
_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
_SEARCH = "search_jobs"
_DETAIL = "get_job_details"


class AllowanceReached(BoardFetchError):
    pass


class MissingListing(BoardFetchError):
    pass


def _restriction(response):
    # Only inspect error responses. Listings can contain arbitrary text.
    match = re.search(r"\b(employee_required|connector_not_enabled)\b", response.text)
    return match[1] if match else None


def usage(db, day):
    with connect_db(db, read_only=True) as conn:
        return conn.execute(
            "SELECT requests, searches, details FROM nextplay_usage WHERE day=?", (day,)
        ).fetchone() or (0, 0, 0)


def _field(props, *names):
    lookup = {name.replace("_", "").lower(): name for name in props}
    return next((lookup[n] for n in names if n in lookup), None)


def _arguments(schema, values):
    props = schema["properties"]
    if None in values or set(schema.get("required", ())) - values.keys():
        # Show field names only. Never print the tool description, result or user input.
        keys = ", ".join(k for k in props if re.fullmatch(r"[a-zA-Z_]{1,36}", k))[:180]
        raise BoardFetchError(f"Unsupported Next Play input schema. Fields [{keys}]")
    return values


class Client:
    def __init__(self, db, day, http, *, interval=0.65):
        self.db, self.day, self.http = db, day, http
        self.interval, self.next_at = interval, 0
        self.headers = {"Accept": "application/json, text/event-stream"}
        self.token = None
        self.tools = {}
        self.number = 0
        self.refreshed = False

    def _reserve(self, params):
        # A timed-out, repeated or empty page can still spend the entire allowance.
        name = params.get("name")
        details = 0
        if name == _DETAIL:
            # An array of IDs costs one HTTP request but one detail per requested job.
            (value,) = params["arguments"].values()
            details = len(value) if isinstance(value, list) else 1
        with connect_db(self.db) as c:
            c.execute("BEGIN IMMEDIATE")
            if (c.execute("SELECT MAX(retry_after) FROM nextplay_usage").fetchone()[0] or 0) > time.time():
                raise AllowanceReached("Next Play requested a cooldown.")
            c.execute("INSERT OR IGNORE INTO nextplay_usage(day) VALUES(?)", (self.day,))
            charged = c.execute(
                """UPDATE nextplay_usage SET requests=requests+1, searches=searches+:s,
                details=details+:d WHERE day=:day AND requests < :total
                AND searches+:s <= :searches AND details+:d <= :details""",
                {
                    "day": self.day,
                    "s": int(name == _SEARCH),
                    "d": details,
                    "total": MAX_REQUESTS,
                    "searches": MAX_SEARCHES,
                    "details": MAX_DETAILS,
                },
            ).rowcount
            if not charged:
                raise AllowanceReached("Next Play daily allowance reached.")

    def _rpc(self, method, params):
        notice = method == "notifications/initialized"
        body = {"jsonrpc": "2.0", "method": method, "params": params}
        self.number += 1
        if not notice:
            body["id"] = self.number
        if self.token is None:
            self.token = access_token(self.db, self.http)
        while True:
            time.sleep(max(0, self.next_at - time.monotonic()))
            self._reserve(params)
            self.next_at = time.monotonic() + self.interval
            response = self.http.post(
                RESOURCE,
                headers={**self.headers, "Authorization": "Bearer " + self.token},
                json=body,
                follow_redirects=False,
            )
            if response.status_code in (400, 401, 403) and (reason := _restriction(response)):
                suspend(self.db, self.token, reason)
            if response.status_code != 401 or self.refreshed:
                break
            self.refreshed = True
            self.token = access_token(self.db, self.http, expired=self.token)
        if response.status_code == 429:
            until = retry_after_timestamp(response.headers.get("Retry-After", ""))
            with connect_db(self.db) as c:
                c.execute("UPDATE nextplay_usage SET retry_after=? WHERE day=?", (until, self.day))
            raise AllowanceReached("Next Play rate limited this connection.")
        if response.status_code in (401, 403):
            raise BoardFetchError(LOGIN)
        if not response.is_success:
            raise BoardFetchError(f"Next Play {method} returned HTTP {response.status_code}.")
        if notice:
            return
        data = response.json()
        if not isinstance(data, dict) or data.get("id") != self.number or data.get("jsonrpc") != "2.0":
            raise BoardFetchError("Unexpected Next Play response envelope.")
        result = data.get("result")
        if not isinstance(result, dict) or result.get("isError") or "error" in data:
            if reason := _restriction(response):
                suspend(self.db, self.token, reason)
            if params.get("name") == _DETAIL and re.search(
                r"job_not_found|job (?:was )?not found", response.text, re.IGNORECASE
            ):
                raise MissingListing("Next Play no longer lists this job.")
            raise BoardFetchError(
                f"Next Play rejected {params.get('name', method)}. Check the connection and tool schema."
            )
        if method == "initialize":
            version = result.get("protocolVersion")
            if version not in _VERSIONS:
                raise BoardFetchError("Unsupported Next Play MCP protocol.")
            self.headers["MCP-Protocol-Version"] = version
            if session := response.headers.get("Mcp-Session-Id"):
                self.headers["Mcp-Session-Id"] = session
        return result

    def connect(self):
        self._rpc(
            "initialize",
            {
                "protocolVersion": _VERSIONS[0],
                "capabilities": {},
                "clientInfo": {"name": "jobagent", "version": "0.0.33"},
            },
        )
        self._rpc("notifications/initialized", {})
        params = {}
        for _ in range(3):
            result = self._rpc("tools/list", params)
            for tool in result["tools"]:
                if tool["name"] in {_SEARCH, _DETAIL}:
                    self.tools[tool["name"]] = tool["inputSchema"]
            if _SEARCH in self.tools and _DETAIL in self.tools:
                return
            if not result.get("nextCursor"):
                break
            params = {"cursor": result["nextCursor"]}
        raise BoardFetchError("Next Play did not offer both read-only job tools.")

    def _call(self, name, args):
        if name not in {_SEARCH, _DETAIL}:
            raise BoardFetchError("Only Next Play job search and details are allowed.")
        answer = self._rpc("tools/call", {"name": name, "arguments": _arguments(self.tools[name], args)})
        if isinstance(answer.get("structuredContent"), (dict, list)) and answer["structuredContent"]:
            return answer["structuredContent"]
        blocks = [c["text"] for c in answer.get("content", []) if c.get("type") == "text"]
        body = "\n".join(blocks).strip()
        try:
            return json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", body))
        except ValueError:
            if name == _DETAIL and len(blocks) > 1:
                try:
                    return [json.loads(block) for block in blocks]
                except ValueError:
                    pass
            return body

    def search(self, phrase, offset):
        props = self.tools[_SEARCH]["properties"]
        query = _field(
            props,
            "query",
            "q",
            "search",
            "keyword",
            "keywords",
            "searchquery",
            "searchterm",
            "text",
            "rolequery",
            "rolekeywords",
            "jobtitles",
            "jobtitle",
            "title",
            "role",
            "roles",
        )
        limit = _field(props, "limit", "pagesize", "take")
        start = _field(props, "offset", "skip")
        if offset < 0 or offset > MAX_OFFSET:
            raise BoardFetchError("Next Play offset out of range.")
        args = {query: [phrase] if props.get(query, {}).get("type") == "array" else phrase, limit: PAGE_SIZE}
        if start or offset:
            args[start] = offset
        order = _field(props, "sort", "sortby", "order")
        for choice in props.get(order, {}).get("enum", []):
            if str(choice).lower() in {"newest", "recent", "date_desc", "posted_at_desc", "newest_first"}:
                args[order] = choice
                break
        return self._call(_SEARCH, args)

    def _detail_input(self):
        props = self.tools[_DETAIL]["properties"]
        name = _field(props, "ids", "jobids", "jobid", "id", "jobuuid", "jobidentifier", "slug", "joburl", "url")
        field = props.get(name, {})
        plural = name and name.replace("_", "").lower() in {"ids", "jobids"}
        array = field.get("type") == "array" or (plural and field.get("type") != "string")
        # Only group requests when the server advertises its array limit.
        limit = field.get("maxItems")
        size = min(MAX_DETAILS, limit) if array and type(limit) is int and limit > 0 else 1
        return name, array, size

    @property
    def detail_batch_size(self):
        return self._detail_input()[2]

    def detail(self, key, *others):
        name, array, size = self._detail_input()
        if len(others) + 1 > size:
            raise BoardFetchError("Next Play detail request exceeds the advertised batch size.")
        values = [key, *others]
        if name and name.lower().endswith("url"):
            values = [f"https://nextplay.so/jobs/{item}" for item in values]
        value = values if array else values[0]
        return self._call(_DETAIL, {name: value})
