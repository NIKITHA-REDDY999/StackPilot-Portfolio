"""Check the current production bundle in Chromium with disposable data."""

import argparse
import os
from pathlib import Path
import tempfile
from uuid import uuid4

import httpx

from backend.tests.integration.phase3_screenshots import previous_build
from backend.tests.integration.windows_acceptance import ROOT, chromium, fixture_projects, free_port, http_ok, poll, post

WIDTHS = (1920, 1440, 1280, 768, 390)


def responsive(ui, url, expected):
    if ui.js("location.href") != url:
        ui.go(url)
    poll(lambda: ui.contains(expected), 60)
    for width in WIDTHS:
        ui.call("Emulation.setDeviceMetricsOverride", width=width, height=850, deviceScaleFactor=1, mobile=False)
        ui.js("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve(true))))")
        dimensions = ui.js("""({ width: innerWidth, scroll: document.documentElement.scrollWidth,
          overflow: [...document.querySelectorAll('body *')].filter(node => node.getBoundingClientRect().right > innerWidth)
                    .slice(0, 8).map(node => [node.tagName, node.getAttribute('class')]) })""")
        assert dimensions["width"] == width and dimensions["scroll"] <= width, (url, width, dimensions)
    for _ in range(4):
        ui.call("Input.dispatchKeyEvent", type="keyDown", key="Tab", code="Tab", windowsVirtualKeyCode=9)
        ui.call("Input.dispatchKeyEvent", type="keyUp", key="Tab", code="Tab", windowsVirtualKeyCode=9)
        if ui.js("document.activeElement.matches(':focus-visible')"):
            break
    assert ui.js("document.activeElement.matches(':focus-visible')"), url
    # Read computed colors from actual controls, including the palette used by disabled buttons.
    bad = ui.js("""(() => {
      const channels = c => c.match(/[0-9.]+/g).slice(0, 3).map(x => Number(x) / 255);
      const light = c => channels(c).map(x => x <= .04045 ? x / 12.92 : ((x + .055) / 1.055) ** 2.4)
                                    .reduce((sum, x, i) => sum + x * [.2126, .7152, .0722][i], 0);
      return Array.from(document.querySelectorAll('button, .button-link'))
        .filter(e => e.getClientRects().length)
        .map(e => { const s = getComputedStyle(e); const pair = [light(s.color), light(s.backgroundColor)].sort((a,b)=>a-b);
                    return { label: e.textContent.trim(), contrast: (pair[1] + .05) / (pair[0] + .05) }; })
        .filter(x => x.contrast < 4.5);
    })()""")
    assert not bad, (url, bad)
    interactive_roles = {"button", "link", "textbox", "checkbox", "combobox", "radio", "searchbox"}
    tree = ui.call("Accessibility.getFullAXTree")["nodes"]
    unnamed = [node["role"]["value"] for node in tree
               if not node["ignored"] and node.get("role", {}).get("value") in interactive_roles
               and not node.get("name", {}).get("value", "").strip()]
    assert not unnamed, (url, unnamed)
    print(f"PASS five widths, visible keyboard focus, control contrast and accessible names: {url.split('/', 3)[-1]}", flush=True)


def sidebar_keyboard(ui):
    ui.call("Emulation.setDeviceMetricsOverride", width=1280, height=850, deviceScaleFactor=1, mobile=False)
    for expected, expanded in (("Collapse navigation", "false"), ("Expand navigation", "true")):
        target = f'document.activeElement.getAttribute("aria-label") === "{expected}"'
        for _ in range(24):
            if ui.js(target):
                break
            ui.call("Input.dispatchKeyEvent", type="keyDown", key="Tab", code="Tab", windowsVirtualKeyCode=9)
            ui.call("Input.dispatchKeyEvent", type="keyUp", key="Tab", code="Tab", windowsVirtualKeyCode=9)
        assert ui.js(target), expected
        ui.call("Input.dispatchKeyEvent", type="keyDown", key=" ", code="Space", text=" ", windowsVirtualKeyCode=32)
        ui.call("Input.dispatchKeyEvent", type="keyUp", key=" ", code="Space", windowsVirtualKeyCode=32)
        poll(lambda: ui.js(f'document.querySelector("button[aria-controls=workspace-nav]")'
                           f'.getAttribute("aria-expanded") === "{expanded}"'))
    print("PASS keyboard-only sidebar collapse and expansion", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build-dir", type=Path, default=ROOT / "frontend/.next-stackpilot")
    build = parser.parse_args().build_dir.resolve()
    with tempfile.TemporaryDirectory(prefix=".stackpilot-qa-", dir=ROOT, ignore_cleanup_errors=True) as directory:
        work = Path(directory)
        sources = work / "sources"
        sources.mkdir()
        python, _ = fixture_projects(sources)
        data = work / "data"
        port = free_port()
        env = dict(os.environ, STACKPILOT_DATA_DIR=str(data), STACKPILOT_UI_PORT=str(port))
        base = f"http://localhost:{port}"
        with previous_build(work, env, build), chromium(work) as (ui, _):
            poll(lambda: http_ok(base + "/api/v1/health"), 100)
            responsive(ui, base + "/setup", "Create your account")
            responsive(ui, base + "/login", "Sign in")
            credentials = {"username": "ui-matrix", "password": uuid4().hex}
            with httpx.Client(base_url=base, timeout=80) as client:
                post(client, "/auth/setup", credentials, 201)
                grant = post(client, "/import-roots/preview", {"path": str(sources)})
                post(client, "/import-roots/confirm", {"confirmation_token": grant["confirmation_token"]}, 201)
                preview = post(client, "/projects/preview", {"path": str(python)})
                project = post(client, "/projects/import", {"confirmation_token": preview["confirmation_token"]}, 201)
                post(client, f"/projects/{project['id']}/analyze")
                post(client, f"/projects/{project['id']}/plans", status=201)
            ui.form_login(credentials["username"], credentials["password"])
            poll(lambda: ui.js("location.pathname") == "/dashboard" and ui.contains("ui-matrix"))
            for route, text in (("/dashboard", "Overview"), ("/dashboard/projects", "python-app"),
                                (f"/dashboard/projects/{project['id']}", "Deployment readiness"),
                                ("/dashboard/deployments", "No deployments yet"),
                                ("/dashboard/settings", "Local Docker"),
                                ("/dashboard/monitoring", "Workspace status"),
                                ("/dashboard/containers", "No deployments to monitor"),
                                ("/dashboard/incidents", "No matching incidents"),
                                ("/dashboard/troubleshooting", "No matching incidents"),
                                ("/dashboard/notifications", "No notifications")):
                responsive(ui, base + route, text)
                if route == "/dashboard":
                    sidebar_keyboard(ui)


if __name__ == "__main__":
    main()
