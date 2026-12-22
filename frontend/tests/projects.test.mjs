import assert from "node:assert/strict";
import test from "node:test";
import { api } from "../lib/api.ts";

test("project import sends a path for preview and only the token for confirmation", async (t) => {
  const fetch = t.mock.method(globalThis, "fetch", async () => Response.json({}));
  await api.previewFolder("project", "C:/projects/example");
  await api.confirmFolder("project", "fixture-confirmation");
  const [[preview, previewOptions], [confirm, confirmOptions]] =
    fetch.mock.calls.map((call) => call.arguments);
  assert.equal(preview, "/api/v1/projects/preview");
  assert.deepEqual(JSON.parse(previewOptions.body), { path: "C:/projects/example" });
  assert.equal(confirm, "/api/v1/projects/import");
  assert.deepEqual(JSON.parse(confirmOptions.body), { confirmation_token: "fixture-confirmation" });
  assert.equal(confirmOptions.headers.get("x-stackpilot-request"), "1");
});

test("plan review submits the displayed hash without submitting commands", async (t) => {
  const fetch = t.mock.method(globalThis, "fetch", async () => Response.json({}));
  for (const decision of ["approve", "reject"]) {
    await api.decidePlan("fixture-id", "a".repeat(64), decision);
    const [url, options] = fetch.mock.calls.at(-1).arguments;
    assert.equal(url, `/api/v1/plans/fixture-id/${decision}`);
    assert.deepEqual(JSON.parse(options.body), { plan_hash: "a".repeat(64) });
    assert.equal(options.credentials, "include");
  }
});
