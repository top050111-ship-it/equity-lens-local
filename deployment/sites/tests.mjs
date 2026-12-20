import assert from "node:assert/strict";
import test from "node:test";
import { createGateway } from "./gateway.mjs";

const origin = "https://equity.example.test";
const env = {
  EQUITY_HOSTED_API_ORIGIN: "https://api.example.test",
  EQUITY_SITES_ISSUER: origin,
  EQUITY_SITES_BRIDGE_SECRET: "SyntheticGatewayAssertionKey0000000000000000000",
};
const route = "/api/hosted/portfolio";

test("production worker rejects anonymous requests and serves only staged assets", async () => {
  const worker = createGateway({"/hosted.html": ["text/html", btoa("<title>Equity</title>")]});
  assert.equal((await worker.fetch(new Request(origin + route), env)).status, 401);
  assert.equal((await worker.fetch(new Request(origin + "/.env"), env)).status, 404);
  const page = await worker.fetch(new Request(origin + "/"), env);
  assert.match(page.headers.get("Content-Security-Policy"), /connect-src 'self'/);
  assert.equal((await (await worker.fetch(new Request(origin + "/app-config"), env)).json()).synthetic_login, false);
});

test("gateway keeps identity server-side and forwards only the app cookie", async t => {
  const worker = createGateway({});
  const callback = t.mock.method(globalThis, "fetch", async (url, request) => {
    assert.equal(url, env.EQUITY_HOSTED_API_ORIGIN + route);
    assert.equal(request.headers.get("cookie"), "__Host-equity_session=" + "x".repeat(43));
    assert.equal(request.headers.get("x-browser-key"), null);
    const token = request.headers.get("authorization").slice(7);
    const claims = JSON.parse(Buffer.from(token.split(".")[1], "base64url").toString());
    assert.equal(claims.sub, "fixture-user");
    assert.equal(claims.iss, origin);
    assert.equal(claims.path, route);
    assert.equal(claims.exp - claims.iat, 20);
    return new Response("{}", {headers: {"content-type": "application/json"}});
  });
  const identity = {"oai-authenticated-user-id": "fixture-user", "oai-authenticated-user-email": "fixture@example.test"};
  const response = await worker.fetch(new Request(origin + route, {headers: {
    ...identity, "Cookie": "another_cookie=mock-unrelated; __Host-equity_session=" + "x".repeat(43),
    "Authorization": "Bearer discarded", "X-Browser-Key": "mock-do-not-forward",
  }}), env);
  assert.equal(response.status, 200);
  assert.equal(callback.mock.callCount(), 1);
  assert.equal(response.headers.get("cache-control"), "no-store, private");
  assert.equal((await worker.fetch(new Request(origin + route, {
    method: "PUT", headers: {...identity, Origin: "https://other.example.test"}, body: "{}",
  }), env)).status, 403);
  assert.equal(callback.mock.callCount(), 1);
});

test("redirects and missing production settings fail closed", async t => {
  const worker = createGateway({});
  const identity = {"oai-authenticated-user-id": "fixture-user", "oai-authenticated-user-email": "fixture@example.test"};
  t.mock.method(globalThis, "fetch", async () => new Response(null, {status: 307, headers: {Location: "https://other.example.test/"}}));
  assert.equal((await worker.fetch(new Request(origin + route, {headers: identity}), env)).status, 502);
  assert.equal((await worker.fetch(new Request(origin + route, {headers: identity}), {...env, EQUITY_HOSTED_API_ORIGIN: "http://localhost:8000"})).status, 503);
});
