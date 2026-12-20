/** Local synthetic harness. This file is never included in the Worker build. */
import { createServer } from "node:http";
import { Readable } from "node:stream";
import { spawn, spawnSync } from "node:child_process";
import { randomBytes } from "node:crypto";
import { mkdirSync } from "node:fs";
import { join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { setTimeout as pause } from "node:timers/promises";
import { readAssets } from "./build.mjs";
import { createGateway } from "./gateway.mjs";

const root = fileURLToPath(new URL("../../", import.meta.url));
const here = fileURLToPath(new URL(".", import.meta.url));
const local = join(here, ".local");
mkdirSync(local, {recursive: true, mode: 0o700});
const assets = await readAssets(join(root, "frontend/dist-hosted"));
const names = new Set(["owner", "alice", "bob", "visitor"]);
const cookie = "equity_fixture";
const argument = (name) => {
  const args = process.argv.slice(2);
  const i = args.indexOf("--" + name);
  return i >= 0 ? args[i + 1] : args.find(arg => arg.startsWith("--" + name + "="))?.split("=").at(-1);
};
const port = Number(argument("port") ?? process.env.PORT ?? 5173);
const host = argument("host") ?? process.env.EQUITY_SYNTHETIC_HOST ?? "127.0.0.1";
const publicOrigin = process.env.CODEX_PREVIEW_HOST
  ? "https://" + process.env.CODEX_PREVIEW_HOST
  : argument("origin");
if (publicOrigin) {
  const url = new URL(publicOrigin);
  if (!["http:", "https:"].includes(url.protocol) || url.origin !== publicOrigin) {
    throw new Error("Set the synthetic browser origin to a complete origin without a path.");
  }
}
const apiPort = Number(process.env.EQUITY_SYNTHETIC_API_PORT ?? 3011);
const apiOrigin = "http://127.0.0.1:" + apiPort;
const database = process.env.EQUITY_SYNTHETIC_DATABASE ?? `sqlite+pysqlite:///${join(local, "equity.sqlite")}`;
const db = database.startsWith("sqlite+pysqlite:") ? null : new URL(database);
if (db && (db.hostname !== "127.0.0.1" && db.hostname !== "localhost")) {
  throw new Error("The synthetic harness requires a dedicated loopback DB.");
}
if (apiPort === port) throw new Error("Use separate synthetic API and frontend ports.");
const python = process.env.EQUITY_SYNTHETIC_PYTHON ?? resolve(root, ".venv-hosted/bin/python");
const env = {
  ...process.env, EQUITY_HOSTED_ENV: "local", EQUITY_HOSTED_PROVIDER: "mock",
  EQUITY_HOSTED_DATABASE_URL: database, EQUITY_HOSTED_ADMINS: "owner@example.test",
  EQUITY_SITES_BRIDGE_SECRET: randomBytes(36).toString("base64url"),
  EQUITY_HOSTED_API_ORIGIN: apiOrigin, EQUITY_SITES_ISSUER: "urn:equity-lens:synthetic",
};
const options = {cwd: join(root, "backend"), env, stdio: "inherit"};
if (spawnSync(python, ["-m", "hosted.worker", "init-db"], options).status !== 0) throw new Error("Synthetic DB setup failed.");
const api = spawn(python, ["-m", "uvicorn", "hosted.app:create_app", "--factory", "--port", String(apiPort),
                           "--host", "127.0.0.1", "--no-access-log"], options);
const worker = spawn(python, ["-m", "hosted.worker", "run"], options);
const gateway = createGateway(assets, {
  local: true,
  identity(request) {
    const account = request.headers.get("cookie")?.match(/(?:^|;\s*)equity_fixture=([a-z]+)(?:;|$)/)?.[1];
    return names.has(account) ? {id: "fixture-" + account, email: account + "@example.test"} : null;
  },
});
const server = createServer(async (incoming, outgoing) => {
  try {
    // Cloud can forward an internal Host while the browser sends its HTTPS
    // preview Origin. The launcher supplies the browser-facing host.
    const expected = new URL(publicOrigin ?? "http://" + incoming.headers.host);
    const target = incoming.url ?? "/";
    const remote = new URL(target, expected);
    if (!target.startsWith("/") || remote.origin !== expected.origin) {
      return outgoing.writeHead(400, {"Cache-Control": "no-store"}).end();
    }
    const redirect = (cookies = []) => {
      outgoing.writeHead(303, {"Location": "/", "Set-Cookie": cookies, "Cache-Control": "no-store"}).end();
    };
    const erasedSession = "equity_dev_session=; Max-Age=0; Path=/; HttpOnly; SameSite=Lax";
    if (incoming.method === "GET" && remote.pathname === "/_synthetic/sign-in") {
      const account = remote.searchParams.get("account");
      if (!names.has(account)) return outgoing.writeHead(404).end();
      return redirect([`${cookie}=${account}; Path=/; HttpOnly; SameSite=Lax`, erasedSession]);
    }
    if (incoming.method === "GET" && remote.pathname === "/signout-with-chatgpt") {
      return redirect([`${cookie}=; Max-Age=0; Path=/; HttpOnly; SameSite=Lax`, erasedSession]);
    }
    if (incoming.method === "GET" && remote.pathname === "/signin-with-chatgpt") return redirect();
    const hasBody = incoming.method !== "GET" && incoming.method !== "HEAD";
    const request = new Request(remote, {method: incoming.method, headers: incoming.headers,
                                        ...(hasBody ? {body: Readable.toWeb(incoming), duplex: "half"} : {})});
    const response = await gateway.fetch(request, env);
    outgoing.writeHead(response.status, Object.fromEntries(response.headers));
    if (response.body) Readable.fromWeb(response.body).pipe(outgoing);
    else outgoing.end();
  } catch {
    if (!outgoing.headersSent) outgoing.writeHead(500, {"Cache-Control": "no-store"}).end();
    else outgoing.destroy();
  }
});
function shutdown() {
  api.kill();
  worker.kill();
  server.close();
}
process.on("SIGINT", shutdown);
process.on("SIGTERM", shutdown);
api.on("exit", shutdown);
worker.on("exit", shutdown);

// The preview launcher reports readiness as soon as the HTTP port opens.
// Wait for the API to verify its database before opening that port.
const deadline = Date.now() + 10_000;
while (true) {
  if (api.exitCode !== null || worker.exitCode !== null || Date.now() >= deadline) {
    shutdown();
    throw new Error("The synthetic API or worker could not start.");
  }
  const health = await fetch(apiOrigin + "/health", {signal: AbortSignal.timeout(500)}).catch(() => null);
  if (health?.ok) {
    server.listen(port, host, () => process.stdout.write(`Synthetic Equity Lens listening on http://${host}:${port}\n`));
    break;
  }
  await pause(100);
}
