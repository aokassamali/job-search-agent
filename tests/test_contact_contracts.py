from datetime import UTC, datetime
import json

import httpx
import pytest

from jobagent.providers.contacts import SEARCH, Directory, _free, _priced


PRICE = {"type": "PER_RESULT", "currency": "USD", "amount": 0, "flatFee": 0}
TOOL = {"provider": "sft", "endpoint": SEARCH, "price": PRICE}


@pytest.mark.parametrize("change", [{"amount": False}, {"currency": "EUR"}, {"serviceFee": 1},
                                    {"flatFee": True}, {"notes": "extra charge"}, {"amount": {"value": 0}}])
def test_monid_price_is_explicit_and_unconditional(change):
    assert _free(PRICE) and not _free({**PRICE, **change})
    assert not _priced({**TOOL, "platformFee": 1})


def test_numeric_schema_poll_nested_rate_limit(database, monkeypatch):
    monkeypatch.setenv("MONID_API_KEY", "fictional")
    monkeypatch.setattr("jobagent.providers.contacts.time.sleep", lambda _: None)
    calls = []

    def answer(request):
        calls.append(request.url.path)
        payload = [{"results": [TOOL]},
                   {**TOOL, "inputSchema": {"properties": {"keywords": {"type": "string"}}}},
                   {"status": "RUNNING", "runId": "abc"},
                   {"status": "COMPLETED", "providerResponse": {"httpStatus": 429}, "output": ["secret"]}]
        if len(calls) == 3:
            assert json.loads(request.content)["input"] == {"keywords": "analytics Example"}
        return httpx.Response(200, json=payload[len(calls)-1])

    with httpx.Client(transport=httpx.MockTransport(answer)) as client:
        reader = Directory(database, client, lambda: datetime.now(UTC))
        for _ in range(2):
            assert reader.read(SEARCH, company="Example", topic="analytics") == []
        assert len(calls) == 4 and calls[-1] == "/v1/runs/abc"
        assert "provider rate limit" in reader.notes[-1] and "secret" not in str(reader.notes)


def test_usage_reuse_and_account_guard(database, monkeypatch):
    monkeypatch.setenv("EXA_API_KEY", "fixture")
    monkeypatch.setenv("JOBAGENT_EXA_MONTHLY_SEARCHES", "1")
    calls = []

    def answer(request):
        calls.append(request.url.host)
        return httpx.Response(200, json={"results": []})

    with httpx.Client(transport=httpx.MockTransport(answer)) as client:
        reader = Directory(database, client, lambda: datetime.now(UTC))
        for company in ("Example", "Example", "Another"):
            reader.read("exa", company, "analytics")
        assert len(calls) == 1 and "monthly limit" in reader.notes[-1]
        reader.manual = True
        reader.read("exa", "New", "analytics")
        assert "disabled" in reader.notes[-1]


@pytest.mark.parametrize("code,reason", [(401, "authentication"), (429, "rate limit"), (200, "schema")])
def test_private_diagnostics(database, monkeypatch, code, reason):
    monkeypatch.setenv("EXA_API_KEY", "fixture")
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(code, json={"private": 1}))) as client:
        reader = Directory(database, client, lambda: datetime.now(UTC))
        assert not reader.read("exa", "Example", "analytics")
        assert reason in reader.notes[-1] and "private" not in reader.notes[-1]

def test_operator_check_is_metadata_only(database, monkeypatch):
    from jobagent.providers.contacts import contract_report
    monkeypatch.setenv("MONID_API_KEY","example")
    monkeypatch.setenv("EXA_API_KEY","example")
    calls = []

    def answer(request):
        calls.append(request.url.path)
        assert request.url.host == "api.monid.ai" and calls[-1] in ("/v1/discover", "/v1/inspect")
        if len(calls) == 1:
            return httpx.Response(200, json={"results":[TOOL]})
        return httpx.Response(200, json={**TOOL, "inputSchema":{"properties":{"keywords":{"type":"string"}}}})

    with httpx.Client(transport=httpx.MockTransport(answer)) as client:
        output = " ".join(contract_report(database, client=client))
        assert "zero USD confirmed" in output and "example" not in output
        assert len(calls) == 2 and "email · free endpoint unavailable" in output


def test_slow_monid_run_and_poll_keep_short_metadata_waits_and_search_cap(database, monkeypatch):
    monkeypatch.setenv("MONID_API_KEY", "fixture")
    monkeypatch.setenv("EXA_API_KEY", "fixture")
    monkeypatch.setattr("jobagent.providers.contacts.time.sleep", lambda _: None)
    calls = []

    def answer(request):
        path = request.url.path
        wait = request.extensions["timeout"]["read"]
        calls.append((path, wait))
        if path in ("/v1/run", "/v1/runs/abc") and wait < 6.4:
            raise httpx.ReadTimeout("slow run")
        payloads = {
            "/v1/discover": {"results": [TOOL]},
            "/v1/inspect": {**TOOL, "inputSchema": {"properties": {"keywords": {"type": "string"}}}},
            "/v1/run": {"status": "RUNNING", "runId": "abc"},
            "/v1/runs/abc": {"status": "COMPLETED", "output": [{"name": "Ada Example"}]},
            "/search": {"results": []},
        }
        return httpx.Response(200, json=payloads[path])

    with httpx.Client(transport=httpx.MockTransport(answer)) as client:
        reader = Directory(database, client, lambda: datetime.now(UTC))
        for i in range(3):
            assert reader.read(SEARCH, company=f"Example {i}", topic="analytics") == [{"name": "Ada Example"}]
        assert not reader.read(SEARCH, company="Another", topic="analytics")
        assert "daily limit" in reader.notes[-1]
        reader.read("exa", "Example", "analytics")
    assert calls == [("/v1/discover", 6), ("/v1/inspect", 6)] + [
        ("/v1/run", 20), ("/v1/runs/abc", 20)] * 3 + [("/search", 6)]


def test_profile_run_and_status_keep_twenty_seconds(database, monkeypatch):
    from jobagent.providers.contacts import PROFILE

    monkeypatch.setenv("MONID_API_KEY", "fixture")
    monkeypatch.setattr("jobagent.providers.contacts.time.sleep", lambda _: None)
    tool = dict(TOOL, endpoint=PROFILE)
    waits = []

    def answer(request):
        waits.append(request.extensions["timeout"]["read"])
        return httpx.Response(200, json={
            "/v1/discover": {"results": [tool]},
            "/v1/inspect": {**tool, "inputSchema": {"properties": {"url": {"type": "string"}}}},
            "/v1/run": {"status": "RUNNING", "runId": "check"},
            "/v1/runs/check": {"status": "COMPLETED", "output": {"name": "Mira Example"}},
        }[request.url.path])

    with httpx.Client(transport=httpx.MockTransport(answer)) as client:
        reader = Directory(database, client, lambda: datetime.now(UTC))
        assert reader.read(PROFILE, url="https://www.linkedin.com/in/mira-example") == {"name": "Mira Example"}
    assert waits == [6, 6, 20, 20]
