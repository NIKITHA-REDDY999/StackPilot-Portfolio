import assert from "node:assert/strict";
import test from "node:test";
import { api } from "../lib/api.ts";
import { applicationUrl } from "../lib/deployments.ts";

test("deployment sends only the reviewed hash and the CSRF header", async () => {
  const original = globalThis.fetch;
  let request;
  globalThis.fetch = async (url, options) => {
    request = { url, headers: options.headers, body: JSON.parse(options.body) };
    return new Response('{"id":"fixture"}', { status: 202 });
  };
  try {
    const hash = "b".repeat(64);
    const result = await api.deploy("plan-id", hash);
    assert.equal(result.data.id, "fixture");
    assert.equal(request.url, "/api/v1/plans/plan-id/deploy");
    assert.equal(request.headers.get("X-StackPilot-Request"), "1");
    assert.deepEqual(request.body, { plan_hash: hash });
  } finally {
    globalThis.fetch = original;
  }
});

test("application links use a different loopback hostname from the dashboard", () => {
  assert.equal(applicationUrl(49152, "localhost"), "http://127.0.0.1:49152/");
  assert.equal(applicationUrl(49152, "127.0.0.1"), "http://localhost:49152/");
});

test("explicit public approval sends consent and the reviewed plan hash", async (t) => {
  const fetch = t.mock.method(globalThis, "fetch", async () => new Response('{"id":"fixture"}', { status: 202 }));
  const plan_hash = "c".repeat(64);
  await api.deploy("plan-id", plan_hash, true);
  const [url, options] = fetch.mock.calls[0].arguments;
  assert.equal(url, "/api/v1/plans/plan-id/deploy");
  assert.deepEqual(JSON.parse(options.body), { plan_hash, public_consent: true });
  assert.equal(options.headers.get("X-StackPilot-Request"), "1");
});

test("offline diagnosis reads the selected deployment through the local API", async (t) => {
  const fetch = t.mock.method(globalThis, "fetch", async () =>
    new Response('{"mode":"offline","diagnoses":[]}'));
  const result = await api.deploymentDiagnosis("fixture/id");
  const [url, options] = fetch.mock.calls[0].arguments;
  assert.equal(url, "/api/v1/deployments/fixture%2Fid/diagnosis");
  assert.equal(options.credentials, "include");
  assert.equal(options.method ?? "GET", "GET");
  assert.equal(result.data.mode, "offline");
});
