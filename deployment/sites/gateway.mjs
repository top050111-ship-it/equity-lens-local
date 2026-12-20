/** Sites Worker. Browser identity is accepted only from the Sites dispatch headers. */
const encoder = new TextEncoder();
const API = "/api/hosted/";
const methods = new Set(["GET", "HEAD", "POST", "PUT", "DELETE"]);
const security = {
  "Cache-Control": "no-store, private",
  "Referrer-Policy": "no-referrer",
  "X-Content-Type-Options": "nosniff",
  "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
};

const json = (error, status) => Response.json({error}, {status, headers: security});
const b64 = (bytes) => btoa(String.fromCharCode(...bytes)).replaceAll("+", "-").replaceAll("/", "_").replaceAll("=", "");
const segment = (data) => b64(encoder.encode(JSON.stringify(data)));

export async function bridgeAssertion(request, identity, issuer, secret) {
  const now = Math.floor(Date.now() / 1000);
  const claims = {
    iss: issuer, aud: "equity-lens-hosted", sub: identity.id, email: identity.email,
    iat: now, exp: now + 20, htm: request.method, path: new URL(request.url).pathname,
  };
  // Rate-limit key only: an HMAC of the platform client-IP header, so
  // the raw IP never reaches the API. Whether Sites strips a
  // client-supplied cf-connecting-ip must be verified at deployment
  // (runbook); a forged value can only evade the IP delay, never the
  // per-account limits, and delays never lock anyone out.
  const clientIp = request.headers.get("cf-connecting-ip");
  if (clientIp) {
    const key = await crypto.subtle.importKey("raw", encoder.encode(secret),
      {name: "HMAC", hash: "SHA-256"}, false, ["sign"]);
    const mac = await crypto.subtle.sign("HMAC", key, encoder.encode("ip:" + clientIp));
    claims.iph = [...new Uint8Array(mac)].map(b => b.toString(16).padStart(2, "0")).join("");
  }
  const value = segment({alg: "HS256", typ: "JWT"}) + "." + segment(claims);
  const key = await crypto.subtle.importKey("raw", encoder.encode(secret), {name: "HMAC", hash: "SHA-256"}, false, ["sign"]);
  const sig = await crypto.subtle.sign("HMAC", key, encoder.encode(value));
  return value + "." + b64(new Uint8Array(sig));
}

function dispatchIdentity(request) {
  if (request.headers.has("oai-sites-authorization")) return null;
  const id = request.headers.get("oai-authenticated-user-id");
  const email = request.headers.get("oai-authenticated-user-email");
  return id && email ? {id, email} : null;
}

function sessionCookie(request, name) {
  const pair = request.headers.get("cookie")?.split(";").find(part => part.trimStart().startsWith(name + "="))?.trim();
  return pair && /^[A-Za-z0-9_-]{43}$/.test(pair.slice(name.length + 1)) ? pair : null;
}

export function createGateway(assets, {identity = dispatchIdentity, local = false} = {}) {
  return {
    async fetch(request, env) {
      const url = new URL(request.url);
      if (!methods.has(request.method)) return json("method_not_allowed", 405);
      if (url.pathname === "/app-config") {
        return Response.json({synthetic_login: local, sign_in: "/signin-with-chatgpt", sign_out: "/signout-with-chatgpt"},
                             {headers: security});
      }
      if (!url.pathname.startsWith(API)) {
        if (request.method !== "GET" && request.method !== "HEAD") return json("method_not_allowed", 405);
        const asset = assets[url.pathname === "/" ? "/hosted.html" : url.pathname];
        if (!asset) return json("not_found", 404);
        const [type, encoded] = asset;
        return new Response(request.method === "HEAD" ? null : Uint8Array.from(atob(encoded), byte => byte.charCodeAt(0)),
                            {headers: {...security, "Content-Type": type}});
      }
      const principal = identity(request);
      if (!principal || url.search) return json("sign_in_required", 401);
      const {EQUITY_HOSTED_API_ORIGIN: upstream, EQUITY_SITES_BRIDGE_SECRET: secret, EQUITY_SITES_ISSUER: issuer} = env;
      let base;
      try {
        base = new URL(upstream);
      } catch {
        return json("service_unavailable", 503);
      }
      if (!/^[A-Za-z0-9_-]{43,128}$/.test(secret ?? "") || !issuer || (!local && url.origin !== issuer)
          || base.origin !== upstream || base.username || base.password || (!local && base.protocol !== "https:")) {
        return json("service_unavailable", 503);
      }
      const write = request.method !== "GET" && request.method !== "HEAD";
      if (write && (request.headers.get("origin") !== url.origin || request.headers.get("sec-fetch-site") === "cross-site")) {
        return json("origin_denied", 403);
      }
      if (Number(request.headers.get("content-length")) > 65536) return json("request_too_large", 413);
      const headers = new Headers({Authorization: "Bearer " + await bridgeAssertion(request, principal, issuer, secret)});
      const cookie = sessionCookie(request, local ? "equity_dev_session" : "__Host-equity_session");
      if (cookie) headers.set("Cookie", cookie);
      if (write) {
        headers.set("Origin", issuer);
        headers.set("Content-Type", "application/json");
      }
      const body = write && request.body ? request.body : undefined;
      try {
        const response = await fetch(upstream + url.pathname, {
          method: request.method, headers, body, ...(body ? {duplex: "half"} : {}),
          redirect: "manual", signal: AbortSignal.timeout(25_000),
        });
        if (response.status >= 300 && response.status < 400) return json("upstream_redirect", 502);
        const replyHeaders = new Headers(security);
        for (const name of ["content-type", "content-disposition", "set-cookie", "retry-after"]) {
          const value = response.headers.get(name);
          if (value) replyHeaders.set(name, value);
        }
        return new Response(response.body, {status: response.status, headers: replyHeaders});
      } catch {
        return json("service_unavailable", 503);
      }
    },
  };
}
