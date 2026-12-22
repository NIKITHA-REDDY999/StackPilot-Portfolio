"""Real Docker failure and launcher-restart acceptance with isolated projects."""

import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from uuid import uuid4

import bcrypt
import httpx

from backend.tests.integration.deployment_acceptance import exact_button, fixtures, plan_for, screenshot, wait_deployment
from backend.tests.integration.phase3_screenshots import current_build
from backend.tests.integration.windows_acceptance import ROOT, chromium, free_port, http_ok, poll, post


def launch_plan(client, path):
    plan = plan_for(client, path)
    url = f"/plans/{plan['id']}"
    body = {"plan_hash": plan["plan_hash"]}
    post(client, url + "/approve", body)
    return post(client, url + "/deploy", body, 202)


def main():
    work = Path(tempfile.mkdtemp(dir=ROOT, prefix=".stackpilot-qa-"))
    print(f"Recovery evidence: {work}", flush=True)
    sources, python, node = fixtures(work)
    api_port, ui_port = free_port(), free_port()
    while api_port == ui_port:
        ui_port = free_port()
    env = dict(os.environ, STACKPILOT_DATA_DIR=str(work / "data"),
               STACKPILOT_API_PORT=str(api_port), STACKPILOT_UI_PORT=str(ui_port),
               STACKPILOT_NO_BROWSER="1", STACKPILOT_NO_PAUSE="1")
    base = f"http://localhost:{ui_port}"
    account = {"username": "fixture-owner", "password": uuid4().hex}
    other = {"username": "fixture-other", "password": uuid4().hex}
    identifiers = []

    def ready():
        poll(lambda: http_ok(base + "/api/v1/health"), 120)

    def assert_clean(client, deployment_id, state):
        row = wait_deployment(client, deployment_id, {state}, 150)
        if row["cleanup_pending"]:
            poll(lambda: not client.get(f"/api/v1/deployments/{deployment_id}").json()["cleanup_pending"], 60)
        return row

    with httpx.Client(base_url=base, timeout=90) as client:
        try:
            with current_build(work, env):
                ready()
                post(client, "/auth/setup", account, 201)
                with sqlite3.connect(work / "data/stackpilot.db") as db:
                    hashed = bcrypt.hashpw(other["password"].encode(), bcrypt.gensalt()).decode()
                    db.execute("INSERT INTO users (id, username, password_hash, created_at) VALUES (?, ?, ?, CURRENT_TIMESTAMP)",
                               (uuid4().hex, other["username"], hashed))
                root = post(client, "/import-roots/preview", {"path": str(sources)})
                post(client, "/import-roots/confirm", {"confirmation_token": root["confirmation_token"]}, 201)

                good = launch_plan(client, python)
                identifiers.append(good["id"])
                row = wait_deployment(client, good["id"], {"running"})
                url = row["url"]
                assert httpx.get(url).json() == {"fixture": "python"}

                def observed_sample():
                    history = client.get(f"/api/v1/deployments/{good['id']}/monitoring").json()
                    point = history.get("sample") or {}
                    if point.get("cpu_percent") is not None and point.get("memory_bytes") is not None:
                        assert history["points"] and point["health"] == "healthy"
                        return history

                observed = poll(observed_sample, 150)
                (work / "monitoring-result.json").write_text(json.dumps(observed, indent=2))
                print("PASS real Docker metrics, HTTP check and persisted samples", flush=True)
                monitor_route = f"/deployments/{good['id']}/monitoring"
                verify = {**observed["settings"], "path": "/health", "failures": 2, "startup_grace": 0}
                post(client, monitor_route + "/config", verify)
                httpx.post(url + "fixture-health/true").raise_for_status()

                def detected_health_incident():
                    rows = client.get("/api/v1/incidents", params={"deployment_id": good["id"], "category": "health"}).json()
                    return rows[0] if rows else None

                detected = poll(detected_health_incident, 120)
                assert detected["state"] == "open" and "failures" in detected["evidence"]
                alerts = client.get("/api/v1/notifications").json()
                assert alerts["unread"] and any(item["incident_id"] == detected["id"] for item in alerts["items"])
                if "--screenshots" in sys.argv:
                    with chromium(work) as (ui, _):
                        ui.call("Page.enable")
                        ui.go(base + "/login")
                        ui.form_login(account["username"], account["password"])
                        poll(lambda: ui.js("location.pathname") == "/dashboard")
                        ui.go(base + f"/dashboard/deployments/{good['id']}")
                        poll(lambda: ui.js("!!document.querySelector('.observability-tile svg')"))
                        for width in (1280, 390):
                            ui.call("Emulation.setDeviceMetricsOverride", width=width, height=900, deviceScaleFactor=1, mobile=False)
                            assert ui.js("document.documentElement.scrollWidth <= innerWidth")
                            ui.js("document.querySelector('.observability-grid').scrollIntoView({block: 'start'})")
                            screenshot(ui, work, f"actual-metrics-{width}")
                        ui.call("Emulation.setDeviceMetricsOverride", width=1280, height=900, deviceScaleFactor=1, mobile=False)
                        ui.go(base + "/dashboard/incidents")
                        exact_button(ui, detected["title"])
                        poll(lambda: ui.contains("Evidence strength"))
                        screenshot(ui, work, "actual-incident")
                        ui.go(base + "/dashboard/notifications")
                        poll(lambda: ui.contains(detected["title"]))
                        screenshot(ui, work, "actual-notification")
                post(client, f"/incidents/{detected['id']}", {"state": "acknowledged"})
                httpx.post(url + "fixture-health/false").raise_for_status()
                recovered_incident = poll(lambda: (row if (row := detected_health_incident())["state"] == "resolved" else None), 120)
                assert recovered_incident["resolved_at"]
                post(client, "/notifications/read", status=204)
                assert client.get("/api/v1/notifications").json()["unread"] == 0
                (work / "incident-result.json").write_text(json.dumps(recovered_incident, indent=2))
                print("PASS controlled HTTP failure, evidence, notification, acknowledgement and recovery", flush=True)

                with httpx.Client(base_url=base, timeout=90) as outsider:
                    post(outsider, "/auth/login", other)
                    own_path = f"/deployments/{good['id']}"
                    assert outsider.get("/api/v1" + own_path).status_code == 404
                    assert outsider.get("/api/v1" + own_path + "/logs").status_code == 404
                    post(outsider, own_path + "/actions/remove", status=404)
                    assert httpx.get(url).status_code == 200
                print("PASS second authenticated user cannot inspect, read logs, or remove the deployment", flush=True)

                build_fail = sources / "build-failure"
                shutil.copytree(python, build_fail)
                (build_fail / "requirements.txt").write_text("fastapi==0.0.0\nuvicorn==0.34.3\n")
                failed = launch_plan(client, build_fail)
                identifiers.append(failed["id"])
                assert_clean(client, failed["id"], "failed")
                assert "No matching distribution" in client.get(f"/api/v1/deployments/{failed['id']}/logs").json()["build"]
                print("PASS failed dependency build keeps diagnostic logs and cleans resources", flush=True)

                startup_fail = sources / "startup-failure"
                shutil.copytree(python, startup_fail)
                with (startup_fail / "main.py").open("a") as stream:
                    stream.write("\nraise RuntimeError('fixture startup failure')\n")
                failed = launch_plan(client, startup_fail)
                identifiers.append(failed["id"])
                assert assert_clean(client, failed["id"], "failed")["error_code"] == "CONTAINER_EXITED"
                assert "fixture startup failure" in client.get(f"/api/v1/deployments/{failed['id']}/logs").json()["runtime"]
                print("PASS container startup failure rolls back Docker resources", flush=True)

                package = json.loads((node / "package.json").read_text())
                package["scripts"]["postinstall"] = 'node -e "setTimeout(() => {}, 45000)"'
                (node / "package.json").write_text(json.dumps(package))
                building = launch_plan(client, node)
                identifiers.append(building["id"])
                poll(lambda: "STACKPILOT_LIMITS_VERIFIED" in client.get(
                    f"/api/v1/deployments/{building['id']}/logs").json()["build"], 120)
                print("Stopping StackPilot while a real build is running", flush=True)

            assert httpx.get(url).json() == {"fixture": "python"}
            with current_build(work, env):
                ready()
                assert client.get("/api/v1/auth/me").json()["username"] == account["username"]
                after = wait_deployment(client, good["id"], {"running"})
                assert after["container_id"] == row["container_id"] and after["url"] == url
                recovered = assert_clean(client, building["id"], "failed")
                assert recovered["error_code"] == "DEPLOYMENT_INTERRUPTED"
                print("PASS same account, container, and port persist across restart; interrupted build reconciles and cleans", flush=True)
                if "--engine-restart" in sys.argv:
                    prefix = ["docker", "--host", "npipe:////./pipe/docker_engine"]
                    running = subprocess.check_output([*prefix, "ps", "-q", "--no-trunc"], text=True).split()
                    if running == [row["container_id"]]:
                        try:
                            stopped = subprocess.run(["docker", "desktop", "stop", "--timeout", "60"], timeout=70)
                            assert stopped.returncode == 0
                            assert client.get("/api/v1/health").json()["database"] == "ok"
                            assert client.get(f"/api/v1/deployments/{good['id']}").json()["runtime_available"] is False
                        finally:
                            subprocess.run(["docker", "desktop", "start", "--timeout", "120"], timeout=130)
                        poll(lambda: client.get("/api/v1/system/docker").json()["status"] == "available", 120)
                        after = client.get(f"/api/v1/deployments/{good['id']}").json()
                        if after["status"] != "running":
                            post(client, f"/deployments/{good['id']}/actions/start")
                        resumed = wait_deployment(client, good["id"], {"running"})
                        assert httpx.get(resumed["url"]).json() == {"fixture": "python"}
                        print("PASS real Docker Desktop interruption and restart with only the disposable container running", flush=True)
                    else:
                        print("BLOCKED real Engine restart: another running resource could be interrupted", flush=True)
                prefix = ["docker", "--host", "npipe:////./pipe/docker_engine"]
                unrelated = subprocess.check_output(
                    [*prefix, "container", "create", "--name", f"stackpilot-qa-independent-{uuid4().hex}", row["image_id"]],
                    text=True,
                ).strip()
                try:
                    post(client, f"/deployments/{good['id']}/actions/remove")
                    poll(lambda: client.get(f"/api/v1/deployments/{good['id']}").json()["cleanup_pending"])
                    assert subprocess.run([*prefix, "container", "inspect", unrelated], capture_output=True).returncode == 0
                finally:
                    subprocess.run([*prefix, "container", "rm", unrelated], capture_output=True, check=True)
                assert_clean(client, good["id"], "removed")
                identifiers.remove(good["id"])
                print("PASS removing a deployment never deletes an independent container using the same image", flush=True)
                for identifier in tuple(identifiers):
                    post(client, f"/deployments/{identifier}/actions/remove")
                    assert_clean(client, identifier, "removed")
                    identifiers.remove(identifier)
                if "--cycles" in sys.argv:
                    source = sources / "repeatable-node"
                    shutil.copytree(node, source)
                    package = json.loads((source / "package.json").read_text())
                    package["scripts"].pop("postinstall")
                    (source / "package.json").write_text(json.dumps(package))
                    plan = plan_for(client, source)
                    route = f"/plans/{plan['id']}"
                    decision = {"plan_hash": plan["plan_hash"]}
                    post(client, route + "/approve", decision)
                    for index in range(1, 6):
                        item = post(client, route + "/deploy", decision, 202)
                        identifiers.append(item["id"])
                        row = wait_deployment(client, item["id"], {"running"}, 300)
                        assert httpx.get(row["url"]).json() == {"fixture": "node"}
                        endpoint = f"/deployments/{item['id']}/actions/"
                        post(client, endpoint + "stop")
                        wait_deployment(client, item["id"], {"stopped"})
                        post(client, endpoint + "start")
                        wait_deployment(client, item["id"], {"running"})
                        post(client, endpoint + "restart")
                        wait_deployment(client, item["id"], {"running"})
                        post(client, endpoint + "remove")
                        assert_clean(client, item["id"], "removed")
                        identifiers.remove(item["id"])
                        print(f"PASS consecutive real deployment lifecycle {index}/5", flush=True)
        finally:
            # A failing assertion still gives the same disposable installation a chance to clean itself.
            if identifiers and not http_ok(base + "/api/v1/health"):
                with current_build(work, env):
                    ready()
                    for identifier in identifiers:
                        post(client, f"/deployments/{identifier}/actions/remove")
                        assert_clean(client, identifier, "removed")


if __name__ == "__main__":
    main()
