import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from backend import database
from backend.models import DailyQueryUsage
from backend.query_plans import charge_free_query
from backend.tests.conftest import csrf_headers
from backend.tests.test_tally_upload import NoVerifier, _confirm, client  # noqa: F401


def test_free_and_paid_use_distinct_providers_and_enforce_daily_limit(client, monkeypatch):
    from apps.api.routers import query

    monkeypatch.setenv("PUCHOO_QUERY_PLANS_ENABLED", "true")
    monkeypatch.delenv("PUCHOO_FREE_DAILY_QUERIES", raising=False)
    monkeypatch.setenv("PUCHOO_PAID_USER_IDS", "")
    monkeypatch.setenv("PUCHOO_FREE_MODEL_URL", "http://127.0.0.1:11434/v1/chat/completions")
    monkeypatch.delenv("PUCHOO_FREE_MODEL_NAME", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "unit-test-placeholder")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com/chat/completions")
    calls = []

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def read(self):
            return json.dumps({"choices": [{"message": {
                "content": "SELECT product, SUM(sales) AS total_sales FROM sales GROUP BY product"
            }}]}).encode()

    def respond(request, *, timeout):
        calls.append((request.full_url, json.loads(request.data)["model"], request.has_header("Authorization")))
        return FakeResponse()

    monkeypatch.setattr("apps.core.llm_client.urllib.request.urlopen", respond)
    verifier_calls = []

    def paid_verifier():
        verifier_calls.append("paid")
        return NoVerifier()

    monkeypatch.setattr(query, "get_verifier", paid_verifier)
    user = client.get("/api/v1/auth/me").json()
    assert user["query_plan"] == "free"
    assert user["free_daily_queries"] == 500
    with database.SessionLocal() as db:
        db.add(DailyQueryUsage(user_id=user["id"], day=datetime.now(timezone.utc).date(), count=499))
        db.commit()
    workspace = _confirm(client, "sales.csv", b"product,sales\nPen,50\nPen,50\nBook,40\n").json()["workspace"]["id"]

    def submit():
        return client.post(f"/api/query/{workspace}/generate",
                           json={"question": "Show total sales by product"}, headers=csrf_headers(client))

    def approve(proposal):
        return client.post(f"/api/query/{workspace}/pending/{proposal['pending_id']}/approve",
                           json={"sql_hash": proposal["sql_hash"]}, headers=csrf_headers(client))

    free = submit()
    assert free.status_code == 200, free.text
    assert calls == [("http://127.0.0.1:11434/v1/chat/completions", "qwen2.5-coder:7b", False)]
    denied = submit()
    assert denied.status_code == 429
    assert "500 free queries" in denied.json()["detail"]
    monkeypatch.setenv("PUCHOO_PAID_USER_IDS", user["id"])
    assert client.get("/api/v1/auth/me").json()["query_plan"] == "paid"
    free_result = approve(free.json())
    assert free_result.status_code == 200, free_result.text
    assert not verifier_calls  # Upgrading cannot escalate an existing free proposal.
    paid = submit()
    assert paid.status_code == 200, paid.text
    assert calls[-1][0] == "https://api.deepseek.com/chat/completions" and calls[-1][2]
    assert approve(paid.json()).status_code == 200
    assert verifier_calls == ["paid"]
    second_paid = submit()
    assert second_paid.status_code == 200
    monkeypatch.setenv("PUCHOO_PAID_USER_IDS", "")
    assert approve(second_paid.json()).status_code == 200
    assert verifier_calls == ["paid"]  # Downgrading also prevents a hosted check.
    assert submit().status_code == 429


def test_concurrent_requests_share_quota_and_next_day_resets(client, monkeypatch):
    monkeypatch.setenv("PUCHOO_FREE_DAILY_QUERIES", "3")
    user_id = client.get("/api/v1/auth/me").json()["id"]

    def charge(_index):
        with database.SessionLocal() as db:
            try:
                charge_free_query(db, user_id)
            except HTTPException as denied:
                return denied.status_code
            return 200

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sorted(pool.map(charge, range(8))) == [200] * 3 + [429] * 5
    with database.SessionLocal() as db:
        usage = db.get(DailyQueryUsage, user_id)
        usage.day = datetime.now(timezone.utc).date() - timedelta(days=1)
        db.commit()
    with database.SessionLocal() as db:
        charge_free_query(db, user_id)
        assert db.get(DailyQueryUsage, user_id).count == 1


def test_free_spreadsheet_retries_a_fabricated_answer(client, monkeypatch):
    from apps.api.routers import query

    monkeypatch.setenv("PUCHOO_QUERY_PLANS_ENABLED", "true")
    monkeypatch.setenv("PUCHOO_PAID_USER_IDS", "")
    monkeypatch.setenv("LOCAL_SQL_MAX_ATTEMPTS", "2")
    prompts = []

    def respond(_client, *, system, user, max_tokens=None):
        prompts.append(user)
        if len(prompts) == 1:
            return "SELECT 999 AS total_sales FROM sales"
        return "SELECT SUM(sales) AS total_sales FROM sales"

    monkeypatch.setattr(query.LocalMLXSQLClient, "_chat", respond)
    upload = _confirm(client, "sales.csv", b"product,sales\nPen,50\nBook,40\n").json()
    workspace = upload["workspace"]["id"]
    response = client.post(f"/api/query/{workspace}/generate", json={"question": "Show total sales"},
                           headers=csrf_headers(client))
    assert response.status_code == 200, response.text
    proposal = response.json()
    assert "hard-coded answer" in prompts[1]
    approved = client.post(f"/api/query/{workspace}/pending/{proposal['pending_id']}/approve",
                           json={"sql_hash": proposal["sql_hash"]}, headers=csrf_headers(client))
    assert approved.json()["record"]["rows"] == [{"total_sales": 90}]


@pytest.mark.parametrize("model", ["qwen", "deepseek"])
def test_selected_model_withholds_wrong_spreadsheet_totals(client, monkeypatch, model):
    from apps.api.routers import query

    monkeypatch.setenv("PUCHOO_QUERY_PLANS_ENABLED", "false")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "unit-test-placeholder")
    monkeypatch.setenv("LOCAL_SQL_MAX_ATTEMPTS", "2")
    model_class = query.LocalMLXSQLClient if model == "qwen" else query.DeepSeekSQLClient
    monkeypatch.setattr(
        model_class, "_chat",
        lambda *_args, **_kwargs: "SELECT SUM(quantity) AS total_sales FROM sales",
    )
    upload = _confirm(client, "sales.csv", b"product,sales,quantity\nPen,50,2\nBook,40,1\n").json()
    workspace = upload["workspace"]["id"]
    response = client.post(f"/api/query/{workspace}/generate", json={"question": "Show total sales", "model": model},
                           headers=csrf_headers(client))
    assert response.status_code == 400
    assert "No query was run" in response.json()["detail"]
    assert "pending_id" not in response.json()


def test_manual_switch_routes_each_request_and_preserves_query_model(client, monkeypatch):
    from apps.api.routers import query

    monkeypatch.setenv("PUCHOO_QUERY_PLANS_ENABLED", "false")
    monkeypatch.setenv("PUCHOO_CACHE_ENABLED", "true")
    monkeypatch.setenv("PUCHOO_FREE_DAILY_QUERIES", "1")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "unit-test-placeholder")
    monkeypatch.setenv("PUCHOO_FREE_MODEL_URL", "http://127.0.0.1:11434/v1/chat/completions")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com/chat/completions")
    provider_calls = []
    verify_calls = []

    def answer(model, **_kwargs):
        provider_calls.append(model)
        return "SELECT SUM(sales) AS total_sales FROM sales"

    monkeypatch.setattr(query.LocalMLXSQLClient, "_chat", lambda _client, **kw: answer("qwen", **kw))
    monkeypatch.setattr(query.DeepSeekSQLClient, "_chat", lambda _client, **kw: answer("deepseek", **kw))

    def paid_verifier():
        verify_calls.append("deepseek")
        return NoVerifier()

    monkeypatch.setattr(query, "get_verifier", paid_verifier)
    upload = _confirm(client, "sales.csv", b"product,sales\nPen,50\nBook,40\n").json()
    workspace = upload["workspace"]["id"]

    def submit(model):
        return client.post(f"/api/query/{workspace}/generate",
                           json={"question": "Show total sales", "model": model}, headers=csrf_headers(client))

    assert client.get("/api/v1/auth/me").json()["query_plan"] is None
    assert submit("arbitrary-provider").status_code == 422
    for model, cached in (("qwen", False), ("deepseek", False), ("qwen", True)):
        proposed = submit(model)
        assert proposed.status_code == 200, proposed.text
        proposal = proposed.json()
        assert proposal["sql_model"] == model
        assert bool(proposal.get("cache_hit")) == cached
        approved = client.post(f"/api/query/{workspace}/pending/{proposal['pending_id']}/approve",
                               json={"sql_hash": proposal["sql_hash"]}, headers=csrf_headers(client))
        assert approved.status_code == 200, approved.text
        assert approved.json()["record"]["rows"] == [{"total_sales": 90}]
        assert approved.json()["record"]["sql_model"] == model
        assert bool(approved.json()["record"].get("cache_hit")) == cached
    assert provider_calls == ["qwen", "deepseek"]
    assert verify_calls == ["deepseek"]

    monkeypatch.setenv("PUCHOO_QUERY_PLANS_ENABLED", "true")
    monkeypatch.setenv("PUCHOO_PAID_USER_IDS", "")
    assert submit("deepseek").status_code == 403
    assert provider_calls == ["qwen", "deepseek"]


def _usage_count(user_id):
    with database.SessionLocal() as db:
        usage = db.get(DailyQueryUsage, user_id)
        return 0 if usage is None else usage.count


def test_auth_me_reports_the_server_default_model(client, monkeypatch):
    monkeypatch.setenv("PUCHOO_QUERY_PLANS_ENABLED", "false")
    monkeypatch.delenv("PUCHOO_SQL_PROVIDER", raising=False)
    assert client.get("/api/v1/auth/me").json()["sql_model_default"] == "deepseek"
    monkeypatch.setenv("PUCHOO_SQL_PROVIDER", "local")
    assert client.get("/api/v1/auth/me").json()["sql_model_default"] == "qwen"
    monkeypatch.setenv("PUCHOO_SQL_PROVIDER", "claude")
    assert client.get("/api/v1/auth/me").json()["sql_model_default"] == "claude"
    monkeypatch.setenv("PUCHOO_QUERY_PLANS_ENABLED", "true")
    assert client.get("/api/v1/auth/me").json()["sql_model_default"] is None


def test_omitted_model_keeps_the_server_provider(client, monkeypatch):
    from apps.api.routers import query

    monkeypatch.setenv("PUCHOO_QUERY_PLANS_ENABLED", "false")
    monkeypatch.setenv("PUCHOO_SQL_PROVIDER", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "unit-test-placeholder")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com/chat/completions")
    calls = []

    def answer(_client, **_kwargs):
        calls.append("deepseek")
        return "SELECT SUM(sales) AS total_sales FROM sales"

    class DefaultClient:
        provider_name = "server default"

        def generate_sql(self, **_kwargs):
            calls.append("default")
            return "SELECT SUM(sales) AS total_sales FROM sales"

    monkeypatch.setattr(query, "get_sql_client", lambda: DefaultClient())
    monkeypatch.setattr(
        query,
        "_sql_client",
        lambda model: (_ for _ in ()).throw(AssertionError("explicit model should not be selected"))
        if model is not None
        else DefaultClient(),
    )
    workspace = _confirm(client, "sales.csv", b"product,sales\nPen,50\nBook,40\n").json()["workspace"]["id"]
    response = client.post(
        f"/api/query/{workspace}/generate",
        json={"question": "Show total sales"},
        headers=csrf_headers(client),
    )
    assert response.status_code == 200, response.text
    assert calls == ["default"]
    assert "sql_model" not in response.json()


def test_qwen_falls_back_to_the_existing_local_model_settings(monkeypatch):
    from apps.api.routers import query

    monkeypatch.delenv("PUCHOO_FREE_MODEL_URL", raising=False)
    monkeypatch.delenv("PUCHOO_FREE_MODEL_NAME", raising=False)
    monkeypatch.setenv("LOCAL_SQL_MODEL_URL", "http://127.0.0.1:8080/v1/chat/completions")
    monkeypatch.setenv("LOCAL_SQL_MODEL_NAME", "your-finetuned-qwen-sql-7b")
    client = query._sql_client("qwen")
    assert client.endpoint == "http://127.0.0.1:8080/v1/chat/completions"
    assert client.model == "your-finetuned-qwen-sql-7b"

    monkeypatch.setenv("PUCHOO_FREE_MODEL_URL", "http://127.0.0.1:11434/v1/chat/completions")
    monkeypatch.setenv("PUCHOO_FREE_MODEL_NAME", "qwen2.5-coder:7b")
    client = query._sql_client("qwen")
    assert client.endpoint == "http://127.0.0.1:11434/v1/chat/completions"
    assert client.model == "qwen2.5-coder:7b"


def test_deepseek_selection_keeps_the_configured_verifier(client, monkeypatch):
    from apps.api.routers import query

    monkeypatch.setenv("PUCHOO_QUERY_PLANS_ENABLED", "false")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "unit-test-placeholder")
    calls = []

    def configured_verifier():
        calls.append("configured")
        return NoVerifier()

    monkeypatch.setattr(query, "get_verifier", configured_verifier)
    monkeypatch.setattr(
        query.DeepSeekSQLClient,
        "_chat",
        lambda *_args, **_kwargs: "SELECT SUM(sales) AS total_sales FROM sales",
    )
    workspace = _confirm(client, "sales.csv", b"product,sales\nPen,50\nBook,40\n").json()["workspace"]["id"]
    proposal = client.post(
        f"/api/query/{workspace}/generate",
        json={"question": "Show total sales", "model": "deepseek"},
        headers=csrf_headers(client),
    ).json()
    approved = client.post(
        f"/api/query/{workspace}/pending/{proposal['pending_id']}/approve",
        json={"sql_hash": proposal["sql_hash"]},
        headers=csrf_headers(client),
    )
    assert approved.status_code == 200, approved.text
    assert calls == ["configured"]


def test_free_quota_skips_clarifications_and_early_rejections(client, monkeypatch):
    from apps.api.routers import query

    monkeypatch.setenv("PUCHOO_QUERY_PLANS_ENABLED", "true")
    monkeypatch.setenv("PUCHOO_PAID_USER_IDS", "")
    monkeypatch.setenv("PUCHOO_FREE_DAILY_QUERIES", "5")
    monkeypatch.setattr(
        query.LocalMLXSQLClient,
        "_chat",
        lambda *_args, **_kwargs: "SELECT region, SUM(sales) AS total_sales FROM sales GROUP BY region",
    )
    user_id = client.get("/api/v1/auth/me").json()["id"]
    workspace = _confirm(client, "sales.csv", b"region,sales\nNorth,50\nSouth,40\n").json()["workspace"]["id"]

    rejected = client.post(
        f"/api/query/{workspace}/generate",
        json={"question": "Which region has the best weather forecast?"},
        headers=csrf_headers(client),
    )
    assert rejected.status_code == 400, rejected.text
    assert _usage_count(user_id) == 0

    clarification = client.post(
        f"/api/query/{workspace}/generate",
        json={"question": "Show the best region"},
        headers=csrf_headers(client),
    )
    assert clarification.status_code == 200, clarification.text
    assert clarification.json()["status"] == "clarification_required"
    assert _usage_count(user_id) == 0
    choice = clarification.json()["suggestions"][0]

    follow_up = client.post(
        f"/api/query/{workspace}/generate",
        json={
            "question": "Show the best region",
            "clarifications": [{"reason": clarification.json()["reason"], "choice": choice}],
        },
        headers=csrf_headers(client),
    )
    assert follow_up.status_code == 200, follow_up.text
    assert follow_up.json().get("status") == "pending_approval", follow_up.text
    assert _usage_count(user_id) == 1


def test_team_members_inherit_the_owner_plan(client, monkeypatch):
    from types import SimpleNamespace
    from backend.query_plans import account_query_plan

    monkeypatch.setenv("PUCHOO_QUERY_PLANS_ENABLED", "true")
    owner = client.get("/api/v1/auth/me").json()["id"]
    monkeypatch.setenv("PUCHOO_PAID_USER_IDS", owner)
    member = SimpleNamespace(id="member-1", workspace_owner_id=owner, institute_owner_id=None)
    assert account_query_plan(member) == "paid"
    other = SimpleNamespace(id="member-2", workspace_owner_id="someone-else", institute_owner_id=None)
    assert account_query_plan(other) == "free"
