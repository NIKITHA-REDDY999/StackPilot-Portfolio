"""Live Windows launcher, Next proxy and Chromium local-session checks."""

import hashlib
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile

import httpx

from backend.tests.integration.deployment_acceptance import screenshot
from backend.tests.integration.phase3_screenshots import current_build
from backend.tests.integration.windows_acceptance import ROOT, chromium, free_port, http_ok, poll


def main():
    work = Path(tempfile.mkdtemp(prefix=".stackpilot-qa-", dir=ROOT))
    data = work / "data"
    api_port, ui_port = free_port(), free_port()
    while api_port == ui_port:
        ui_port = free_port()
    env = dict(os.environ, STACKPILOT_DATA_DIR=str(data), STACKPILOT_API_PORT=str(api_port),
               STACKPILOT_UI_PORT=str(ui_port), STACKPILOT_NO_BROWSER="1", STACKPILOT_NO_PAUSE="1",
               STACKPILOT_LOCAL_SESSION="1", STACKPILOT_DEV_LOGIN="0")
    base = f"http://localhost:{ui_port}"
    print(f"Local session evidence: {work}", flush=True)
    if "--open-browser" in sys.argv:
        env["STACKPILOT_NO_BROWSER"] = "0"
        with current_build(work, env):
            poll(lambda: http_ok(base + "/api/v1/health"), 120)
            backend_log = data / "launcher-logs/backend.log"
            poll(lambda: "POST /api/v1/auth/bootstrap HTTP/1.1\" 303" in backend_log.read_text(encoding="utf-8"), 90)
            poll(lambda: "GET /api/v1/auth/me HTTP/1.1\" 200" in backend_log.read_text(encoding="utf-8"), 60)
            print("PASS the launcher opened the default browser and authenticated the dashboard", flush=True)
        return
    count = 5 if "--five-cycles" in sys.argv else 2
    credentials = []
    with chromium(work) as (ui, _), httpx.Client(base_url=base, timeout=30) as client:
        ui.call("Page.enable")
        ui.call("Emulation.setDeviceMetricsOverride", width=1280, height=850, deviceScaleFactor=1, mobile=False)
        for cycle in range(count):
            with current_build(work, env):
                poll(lambda: http_ok(base + "/api/v1/health"), 120)
                assert client.get("/api/v1/auth/me").status_code == 401
                assert client.get("/api/v1/monitoring").status_code == 401
                assert client.get("/api/v1/health", headers={"Host": "example.invalid"}).status_code == 400
                assert client.get("/api/v1/health", headers={"Origin": "https://example.invalid"}).status_code == 403
                assert client.get("/login", follow_redirects=False).is_redirect
                assert client.get("/setup", follow_redirects=False).is_redirect
                if cycle:
                    ui.go(base + "/")
                    poll(lambda: ui.contains("Start-StackPilot.bat"))
                page = poll(lambda: next(iter(data.glob(".bootstrap-*.html")), None))
                grant = re.search(r'name="grant" value="([A-Za-z0-9_-]+)"', page.read_text())[1]
                ui.call("Page.navigate", url=page.as_uri(), _timeout=60)
                poll(lambda: ui.js("location.pathname") == "/dashboard"
                     and ui.js("document.querySelector('main h1')?.textContent?.trim()") == "Overview", 90)
                assert not ui.contains("Sign out")
                assert client.post("/api/v1/auth/bootstrap", headers={"Origin": "null"}, data={"grant": grant}).status_code == 403
                status = ui.js("fetch('/api/v1/notifications/read', { method: 'POST' }).then(r => r.status)")
                assert status == 403
                poll(lambda: not page.exists())
                cookies = ui.call("Network.getCookies", urls=[base])["cookies"]
                session = next(cookie for cookie in cookies if cookie["name"] == "stackpilot_session")
                assert session["secure"] and session["httpOnly"]
                credentials.extend((grant, session["value"]))
                entries = ui.call("Page.getNavigationHistory")["entries"]
                assert all(grant not in entry.get("url", "") for entry in entries)
                for filename in ("backend.log", "frontend.log", "migration.log"):
                    logs = (data / "launcher-logs" / filename).read_text(encoding="utf-8")
                    assert not any(value in logs for value in credentials), filename
                ui.call("Page.reload")
                poll(lambda: ui.contains("Overview") and ui.js("location.pathname") == "/dashboard")
                print(f"PASS local bootstrap, browser refresh, origin/Host, CSRF, replay, cookie and log hygiene, cycle {cycle + 1}/{count}", flush=True)
                if not cycle:
                    for route, label in (("monitoring", "Monitoring"), ("incidents", "Incidents"),
                                         ("troubleshooting", "Troubleshooting"), ("notifications", "Notifications"),
                                         ("containers", "Containers")):
                        ui.go(base + "/dashboard/" + route)
                        poll(lambda: ui.js("document.querySelector('main h1')?.textContent") == label)
                        screenshot(ui, work, route)
                        ui.call("Emulation.setDeviceMetricsOverride", width=390, height=850, deviceScaleFactor=1, mobile=False)
                        assert ui.js("document.documentElement.scrollWidth <= innerWidth")
                        screenshot(ui, work, route + "-mobile")
                        ui.call("Emulation.setDeviceMetricsOverride", width=1280, height=850, deviceScaleFactor=1, mobile=False)
                if cycle == count - 1:
                    with sqlite3.connect(data / "stackpilot.db") as db:
                        updated = db.execute("UPDATE sessions SET expires_at = ? WHERE token_hash = ?",
                                             ("2000-01-01 00:00:00", hashlib.sha256(session["value"].encode()).hexdigest()))
                        assert updated.rowcount == 1
                    assert ui.js("fetch('/api/v1/auth/me', { cache: 'no-store' }).then(r => r.status)") == 401
                    print("PASS expired session cookie rejected through the real Next.js proxy", flush=True)
    history = work / "browser-profile/Default/History"
    assert history.is_file(), "Chromium did not write a history database"
    with sqlite3.connect(history.resolve().as_uri() + "?mode=ro", uri=True) as db:
        urls = [row[0] for row in db.execute("SELECT url FROM urls")]
    assert any(url.startswith(base + "/dashboard") for url in urls), "Chromium did not persist a dashboard visit"
    assert not any(value in url for url in urls for value in credentials)
    print("PASS credentials absent from persistent Chromium URL history", flush=True)


if __name__ == "__main__":
    main()
