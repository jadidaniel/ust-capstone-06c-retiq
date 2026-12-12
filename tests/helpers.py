"""Test helpers (no fixtures)."""

from __future__ import annotations

from fastapi.testclient import TestClient


def login(client: TestClient, user_id: str) -> dict[str, str]:
    r = client.post("/api/v1/auth/demo-login", json={"user_id": user_id})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def ask(client: TestClient, headers: dict[str, str], message: str) -> dict:
    r = client.post("/api/v1/chat", json={"message": message}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()
