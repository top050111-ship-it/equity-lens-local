// Stage 4 OIDC login path (default off; the Sites identity flow
// stays primary). This module only builds the authorization-code +
// PKCE redirect and parses the callback; the ID token itself is
// verified server-side (hosted.identity.verify_oidc_token) against
// the configured issuer/audience/JWKS, and the invite/session rules
// then apply unchanged.
//
// Token handling: the ID token is kept in memory only and attached
// as a Bearer header by the caller. It is never written to
// localStorage/sessionStorage, where any XSS could lift it.

export type OidcConfig = {
  issuer: string; clientId: string; redirectUri: string;
  scope?: string;
};

const base64Url = (bytes: Uint8Array) => {
  let binary = "";
  bytes.forEach(byte => { binary += String.fromCharCode(byte); });
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_")
    .replace(/=+$/, "");
};

export async function pkcePair(): Promise<{verifier: string;
                                            challenge: string}> {
  const verifier = base64Url(crypto.getRandomValues(new Uint8Array(32)));
  const digest = await crypto.subtle.digest(
    "SHA-256", new TextEncoder().encode(verifier));
  return {verifier, challenge: base64Url(new Uint8Array(digest))};
}

export function randomToken(): string {
  // state / nonce material (32 random bytes, base64url).
  return base64Url(crypto.getRandomValues(new Uint8Array(32)));
}

export function authorizeUrl(config: OidcConfig, challenge: string,
                             state: string, nonce: string): string {
  // Join under the issuer path: an issuer like
  // https://idp.example/tenant must authorize at
  // /tenant/authorize, not the host root. (Discovery-document
  // endpoints remain the operator's to confirm per IdP.)
  const base = config.issuer.endsWith("/")
    ? config.issuer : config.issuer + "/";
  const url = new URL("authorize", base);
  url.searchParams.set("response_type", "code");
  url.searchParams.set("client_id", config.clientId);
  url.searchParams.set("redirect_uri", config.redirectUri);
  url.searchParams.set("scope", config.scope ?? "openid email");
  url.searchParams.set("code_challenge", challenge);
  url.searchParams.set("code_challenge_method", "S256");
  url.searchParams.set("state", state);
  url.searchParams.set("nonce", nonce);
  return url.toString();
}

// Parse the callback query; returns null unless code+state are
// present and the state matches what this browser sent (CSRF).
export function parseCallback(search: string,
                              expectedState: string): {code: string} | null {
  const params = new URLSearchParams(search);
  const code = params.get("code");
  const state = params.get("state");
  if (!code || !state || state !== expectedState) return null;
  if (params.get("error")) return null;
  return {code};
}
