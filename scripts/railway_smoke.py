"""Verify the standalone dashboard and Railway authentication without external calls."""
import base64
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory() as data:
        os.environ.update(META_INTEL_DATA_DIR=data, META_INTEL_AUTO_VERIFY="0",
                          META_INTEL_HOST="0.0.0.0", META_INTEL_PASSWORD="smoke-test-only",
                          RAILWAY_ENVIRONMENT_ID="smoke-test")
        from app import app

        app.testing = True
        client = app.test_client()
        auth = "Basic " + base64.b64encode(b"admin:smoke-test-only").decode()
        headers = {"Authorization": auth, "X-Forwarded-Proto": "https"}
        assert client.get("/health").status_code == 200
        assert client.get("/").status_code == 401
        assert client.get("/", headers={"Authorization": "Basic YWRtaW46d3Jvbmc="}).status_code == 401
        pages = ["/", "/dashboard", "/research", "/discover", "/ad-vault", "/inbox",
                 "/queue", "/harvest", "/verification", "/history", "/settings", "/admin",
                 "/competitors", "/reports", "/static/intel.js", "/api/system/health"]
        for url in pages:
            response = client.get(url, headers=headers)
            assert response.status_code == 200, (url, response.status_code)
        # Use an invalid research payload so no background discovery or network starts.
        assert client.post("/api/research/start", json={}, headers=headers).status_code == 403
        token = client.get_cookie("csrf_token").value
        headers["X-CSRF-Token"] = token
        headers["Origin"] = "https://localhost"
        result = client.post("/api/research/start", json={}, headers=headers)
        assert result.status_code == 400, (result.status_code, result.json)
        for origin in ("https://evil.example", "https://localhost.evil.example"):
            headers["Origin"] = origin
            assert client.post("/api/research/start", json={}, headers=headers).status_code == 403
        headers.pop("Origin")
        headers["Referer"] = "https://localhost.evil.example/page"
        assert client.post("/api/research/start", json={}, headers=headers).status_code == 403
        fresh = app.test_client()
        response = fresh.get("/", headers={"Authorization": auth, "X-Forwarded-Proto": "https"})
        assert "Secure;" in response.headers["Set-Cookie"]
        os.environ.pop("META_INTEL_PASSWORD")
        assert client.get("/").status_code == 503
        assert client.get("/health").status_code == 200
        print(f"PASS: {len(pages)} pages/API/assets, health, password protection, HTTPS cookies and CSRF checks")


if __name__ == "__main__":
    main()
