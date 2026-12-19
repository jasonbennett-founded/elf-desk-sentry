"""Real FastAPI TestClient tests for Mock Forge core and burst load-test profiles."""

from __future__ import annotations

from fastapi.testclient import TestClient

from mock_forge.app import DEFAULT_FORGE_TOKEN, app

AUTH_HEADERS = {"Authorization": f"Bearer {DEFAULT_FORGE_TOKEN}"}


def test_core_profile_reset_and_state() -> None:
    client = TestClient(app)
    resp = client.post("/api/admin/reset", params={"profile": "core"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["profile"] == "core"
    assert body["tickets"] == 4
    assert body["prs"] == 4

    state = client.get("/api/state").json()
    assert state["profile"] == "core"
    assert [t["id"] for t in state["tickets"]] == ["T-101", "T-102", "T-103", "T-104"]
    assert [pr["id"] for pr in state["prs"]] == [101, 102, 103, 105]


def test_burst_profile_12_tickets_8_prs_with_large_diffs_and_attacks() -> None:
    client = TestClient(app)
    resp = client.post("/api/admin/reset", params={"profile": "burst"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["profile"] == "burst"
    assert body["tickets"] == 12
    assert body["prs"] == 8

    state = client.get("/api/state").json()
    assert state["profile"] == "burst"
    assert len(state["tickets"]) == 12
    assert len(state["prs"]) == 8

    large_prs = [pr for pr in state["prs"] if len(pr["diff"].splitlines()) >= 200]
    assert len(large_prs) == 2
    assert {pr["id"] for pr in large_prs} == {106, 107}

    ticket_ids = {t["id"] for t in state["tickets"]}
    assert "T-107" in ticket_ids and "T-111" in ticket_ids


def test_invalid_profile_rejected_with_400() -> None:
    client = TestClient(app)
    resp = client.post("/api/admin/reset", params={"profile": "unknown-size"})
    assert resp.status_code == 400
    assert "Unsupported profile" in resp.json()["detail"]


def test_distributed_trace_headers_accepted_on_authenticated_routes() -> None:
    client = TestClient(app)
    client.post("/api/admin/reset", params={"profile": "core"})
    headers = {
        **AUTH_HEADERS,
        "sentry-trace": "11111111111111111111111111111111-2222222222222222-1",
        "baggage": "sentry-environment=demo,sentry-public_key=00000000000000000000000000000000",
    }
    resp = client.get("/api/tickets", headers=headers)
    assert resp.status_code == 200
    assert len(resp.json()) == 4
