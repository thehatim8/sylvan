interface RateLimiter {
  limit(options: { key: string }): Promise<{ success: boolean }>;
}

export interface Env {
  GEMINI_API_KEYS: string;
  SYLVAN_ACCESS_TOKENS: string;
  TOKEN_RATE_LIMITER?: RateLimiter;
}

const UPSTREAM_ORIGIN = "https://generativelanguage.googleapis.com";

function parseList(raw: string | undefined): string[] {
  if (!raw) return [];
  const seen = new Set<string>();
  const out: string[] = [];
  for (const part of raw.replace(/\r?\n/g, ",").split(",")) {
    const val = part.trim();
    if (val && !seen.has(val)) {
      seen.add(val);
      out.push(val);
    }
  }
  return out;
}

async function sha256Bytes(value: string): Promise<ArrayBuffer> {
  return crypto.subtle.digest("SHA-256", new TextEncoder().encode(value));
}

function toHex(buf: ArrayBuffer): string {
  return [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

/** Returns a short, non-reversible id of the matched access token (for rate limiting/logs), or null. */
async function verifyAccessToken(request: Request, allowedRaw: string | undefined): Promise<string | null> {
  const allowed = parseList(allowedRaw);
  if (allowed.length === 0) return null;

  const headerToken = request.headers.get("X-Sylvan-Token")?.trim() ?? "";
  const authHeader = request.headers.get("Authorization")?.trim() ?? "";
  const bearerToken = authHeader.toLowerCase().startsWith("bearer ")
    ? authHeader.slice(7).trim()
    : "";
  const candidate = headerToken || bearerToken;
  if (!candidate) return null;

  const candidateHash = await sha256Bytes(candidate);
  let matched = false;
  for (const expected of allowed) {
    const expectedHash = await sha256Bytes(expected);
    if (crypto.subtle.timingSafeEqual(candidateHash, expectedHash)) {
      matched = true;
    }
  }
  return matched ? toHex(candidateHash).slice(0, 16) : null;
}

function isAllowedGeminiPath(pathname: string): boolean {
  return (
    pathname.startsWith("/ws/google.ai.generativelanguage.") ||
    pathname.startsWith("/v1beta/models/") ||
    pathname.startsWith("/v1alpha/models/")
  );
}

function buildUpstreamHeaders(src: Headers, apiKey: string): Headers {
  const headers = new Headers(src);
  headers.delete("X-Sylvan-Token");
  headers.delete("Authorization");
  headers.delete("x-goog-api-key");
  headers.delete("Host");
  headers.set("x-goog-api-key", apiKey);
  return headers;
}

function jsonError(status: number, error: string): Response {
  return new Response(JSON.stringify({ error }), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const url = new URL(request.url);

    if (url.pathname === "/health") {
      return new Response(JSON.stringify({ status: "ok" }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }

    const tokenId = await verifyAccessToken(request, env.SYLVAN_ACCESS_TOKENS);
    if (!tokenId) {
      console.log(JSON.stringify({ event: "auth_denied", path: url.pathname }));
      return jsonError(401, "Unauthorized");
    }

    if (env.TOKEN_RATE_LIMITER) {
      const { success } = await env.TOKEN_RATE_LIMITER.limit({ key: tokenId });
      if (!success) {
        console.log(JSON.stringify({ event: "rate_limited", tokenId, path: url.pathname }));
        return jsonError(429, "Rate limit exceeded for this access token");
      }
    }

    if (!isAllowedGeminiPath(url.pathname)) {
      console.log(JSON.stringify({ event: "path_blocked", path: url.pathname }));
      return jsonError(403, "Forbidden path");
    }

    const keys = parseList(env.GEMINI_API_KEYS);
    if (keys.length === 0) {
      console.log(JSON.stringify({ event: "no_keys_configured", path: url.pathname }));
      return jsonError(503, "No upstream Gemini keys configured");
    }

    const rand = new Uint32Array(1);
    crypto.getRandomValues(rand);
    const startIdx = rand[0] % keys.length;

    const upstreamUrl = new URL(UPSTREAM_ORIGIN);
    upstreamUrl.pathname = url.pathname;
    upstreamUrl.search = url.search;
    upstreamUrl.searchParams.delete("key");

    const isWebSocket = request.headers.get("Upgrade")?.toLowerCase() === "websocket";

    if (isWebSocket) {
      let lastResp: Response | null = null;
      for (let attempt = 0; attempt < keys.length; attempt++) {
        const keySlot = (startIdx + attempt) % keys.length;
        const apiKey = keys[keySlot];
        const wsUrl = new URL(upstreamUrl.toString());
        wsUrl.searchParams.set("key", apiKey);

        const resp = await fetch(wsUrl.toString(), {
          method: request.method,
          headers: buildUpstreamHeaders(request.headers, apiKey),
        });
        console.log(
          JSON.stringify({ event: "ws_proxy", path: url.pathname, status: resp.status, keySlot })
        );
        if (resp.status === 101 || resp.webSocket) {
          return resp;
        }
        lastResp = resp;
        if (resp.status !== 429 && resp.status !== 403) {
          return resp;
        }
      }
      return lastResp ?? jsonError(502, "Upstream WebSocket connection failed");
    }

    const bodyBuffer =
      keys.length > 1 && request.method !== "GET" && request.method !== "HEAD"
        ? await request.arrayBuffer()
        : null;

    let lastResp: Response | null = null;
    for (let attempt = 0; attempt < keys.length; attempt++) {
      const keySlot = (startIdx + attempt) % keys.length;
      const apiKey = keys[keySlot];
      const resp = await fetch(upstreamUrl.toString(), {
        method: request.method,
        headers: buildUpstreamHeaders(request.headers, apiKey),
        body: bodyBuffer !== null ? bodyBuffer : request.body,
      });
      console.log(
        JSON.stringify({ event: "http_proxy", path: url.pathname, status: resp.status, keySlot })
      );
      if (resp.status !== 429 || attempt === keys.length - 1) {
        return resp;
      }
      lastResp = resp;
    }

    return lastResp ?? jsonError(502, "Upstream Gemini request failed");
  },
};
