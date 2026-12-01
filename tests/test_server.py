from __future__ import annotations

import hashlib
import hmac
import json

from fastapi.testclient import TestClient


def test_health_and_webhook_signature(monkeypatch, tmp_path):
    secret = "s" * 32
    monkeypatch.setenv("SANDBOX_BACKEND", "fake")
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", secret)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setenv("CHECKPOINT_PATH", str(tmp_path / "ck.db"))
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))

    from codeguard import server

    with TestClient(server.app) as client:
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["sandbox_backend"] == "fake"

        body = json.dumps({"action": "opened"}).encode()
        bad = client.post("/webhooks/github", content=body,
                          headers={"X-GitHub-Event": "pull_request",
                                   "X-Hub-Signature-256": "sha256=bad"})
        assert bad.status_code == 401

        sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        ignored = client.post("/webhooks/github", content=body,
                              headers={"X-GitHub-Event": "issues",
                                       "X-Hub-Signature-256": sig})
        assert ignored.status_code == 200
        assert ignored.json()["ignored"]

def test_remote_review_forwards_dry_run(monkeypatch):
    from codeguard import server
    from codeguard.models import PullRequestContext

    pr = PullRequestContext(repo="acme/test", number=13)
    calls = []

    def start_review_job(context, *, source, **overrides):
        calls.append((context, source, overrides))
        return "job-real-dry-run"

    class Runtime:
        progress = {}

    monkeypatch.setattr(server, "rt", Runtime())
    monkeypatch.setattr(server, "_pr_from_github", lambda repo, number: pr)
    monkeypatch.setattr(server, "_start_job", start_review_job)

    response = TestClient(server.app).post(
        "/api/reviews", json={"repo": pr.repo, "pr_number": pr.number, "dry_run": True},
    )
    assert response.status_code == 200
    assert calls == [(pr, "api", {"dry_run": True})]
