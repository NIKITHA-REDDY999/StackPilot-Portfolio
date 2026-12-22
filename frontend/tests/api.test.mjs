import assert from "node:assert/strict";
import test from "node:test";
import { api, loginErrorMessage } from "../lib/api.ts";

for (const action of ["setup", "login"]) {
  test(`${action} sends JSON through the same-origin API`, async (t) => {
    const password = "fixture-password";
    const fetch = t.mock.method(globalThis, "fetch", async () => Response.json({}));

    await api[action]("fixture-user", password);

    assert.equal(fetch.mock.callCount(), 1);
    const [url, options] = fetch.mock.calls[0].arguments;
    assert.equal(url, `/api/v1/auth/${action}`);
    const request = new Request(new URL(url, "http://localhost:3000"), options);
    assert.equal(request.method, "POST");
    assert.equal(request.headers.get("content-type"), "application/json");
    assert.equal(request.headers.get("x-stackpilot-request"), "1");
    assert.equal(request.credentials, "include");
    assert.deepEqual(await request.json(), { username: "fixture-user", password });
  });
}

test("a plain-text proxy 500 shows a service error", async (t) => {
  t.mock.method(globalThis, "fetch", async () => new Response("Internal Server Error", { status: 500 }));
  const { error } = await api.login("fixture-user", "fixture-password");
  assert.equal(error.status, 500);
  assert.match(loginErrorMessage(error), /check that the backend is running/i);
});

test("a rejected password and rate limit retain their distinct messages", async (t) => {
  const fetch = t.mock.method(globalThis, "fetch");
  for (const [status, code, message] of [
    [401, "INVALID_CREDENTIALS", "Invalid username or password."],
    [429, "LOGIN_RATE_LIMITED", "Too many failed attempts. Please wait a moment."],
  ]) {
    fetch.mock.mockImplementation(async () => Response.json({ error: { code } }, { status }));
    const { error } = await api.login("fixture-user", "fixture-password");
    assert.equal(loginErrorMessage(error), message);
  }
});
