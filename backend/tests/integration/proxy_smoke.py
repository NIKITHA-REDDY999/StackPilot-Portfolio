"""Opt-in HTTP smoke test through a running Next.js proxy and disposable backend.

Run with python -m tests.integration.proxy_smoke <frontend URL> <fixture parent>.
The target backend must have a fresh, migrated test database.
"""

import json
from pathlib import Path
import sys
from uuid import uuid4

import httpx


def main(origin: str, parent: str) -> None:
    project = Path(parent) / f"stackpilot-smoke-{uuid4().hex}"
    project.mkdir()
    (project / "package.json").write_text(json.dumps({
        "dependencies": {"express": "^5.0.0"}, "engines": {"node": ">=22"},
        "scripts": {"start": "node app.js"},
    }), encoding="utf-8")
    (project / "package-lock.json").write_text("{}", encoding="utf-8")
    (project / "app.js").write_text("app.listen(3000);", encoding="utf-8")
    csrf = {"X-StackPilot-Request": "1"}
    with httpx.Client(base_url=origin, timeout=15) as client:
        def post(path, status, body=None):
            response = client.post("/api/v1" + path, headers=csrf, json=body)
            assert response.status_code == status, (path, response.status_code)
            return response.json() if response.content else None

        assert client.get("/dashboard").status_code == 200
        health = client.get("/api/v1/health")
        assert health.status_code == 200 and health.json()["setup_required"] is True
        credentials = {"username": "proxy-smoke", "password": uuid4().hex}
        post("/auth/setup", 201, credentials)
        post("/auth/logout", 204)
        assert client.get("/api/v1/auth/me").status_code == 401
        post("/auth/login", 200, credentials)
        assert client.get("/api/v1/auth/me").status_code == 200
        root = post("/import-roots/preview", 200, {"path": str(project)})
        post("/import-roots/confirm", 201, {"confirmation_token": root["confirmation_token"]})
        preview = post("/projects/preview", 200, {"path": str(project)})
        imported = post("/projects/import", 201, {"confirmation_token": preview["confirmation_token"]})
        route = "/projects/" + imported["id"]
        assert post(route + "/analyze", 200)["framework"] == "Express"
        plan = post(route + "/plans", 201)
        post("/plans/" + plan["id"] + "/approve", 200, {"plan_hash": plan["plan_hash"]})
        assert client.get("/api/v1" + route).json()["latest_plan"]["approved"]
        post(route + "/archive", 204)
        assert (project / "app.js").is_file()
        post("/auth/logout", 204)
        assert client.get("/api/v1/projects").status_code == 401
    print("Proxy smoke passed: authentication, folder authorization, import, analysis, approval, archive and logout.")


if __name__ == "__main__":
    main(*sys.argv[1:])
