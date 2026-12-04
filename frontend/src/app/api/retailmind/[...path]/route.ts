type RouteContext = { params: Promise<{ path: string[] }> };

import { failure, timeoutResponse, upstreamTimeoutMs } from "@/lib/upstream-policy";

async function proxyRequest(request: Request, context: RouteContext) {
  const { path } = await context.params;
  const method = request.method.toUpperCase();
  const incomingUrl = new URL(request.url);
  const backendBase = process.env.RETAILMIND_API_URL || "http://127.0.0.1:8000";
  const backendPath = path[0] === "retailmind" ? path.slice(1) : path;
  const target = new URL(`/api/${backendPath.map(encodeURIComponent).join("/")}${incomingUrl.search}`, backendBase);
  const headers = new Headers();
  const contentType = request.headers.get("content-type");
  if (contentType) headers.set("content-type", contentType);
  if (process.env.RETAILMIND_API_TOKEN) {
    headers.set("authorization", `Bearer ${process.env.RETAILMIND_API_TOKEN}`);
  }
  const cookie = request.headers.get("cookie");
  if (cookie) headers.set("cookie", cookie);
  // Forward the browser's language preference so API-side messages match.
  const acceptLanguage = request.headers.get("accept-language");
  if (acceptLanguage) headers.set("accept-language", acceptLanguage);
  // The Python service sits behind two proxies and would otherwise see one
  // shared egress address, so its per-IP registration limit would throttle every
  // user as if they were one caller. Netlify sets x-nf-client-connection-ip at
  // the edge; the leftmost forwarded entry is the fallback. A client-supplied
  // value is never copied through (this Headers object starts empty), and the
  // backend re-validates it and collapses anything that is not a single IP to
  // its shared "unknown" bucket.
  const clientIp =
    request.headers.get("x-nf-client-connection-ip")?.trim() ||
    request.headers.get("x-forwarded-for")?.split(",")[0]?.trim() ||
    "";
  if (clientIp) headers.set("x-retailmind-client-ip", clientIp);

  const timeoutMs = upstreamTimeoutMs(backendPath, method);
  try {
    const response = await fetch(target, {
      method,
      headers,
      body: method === "GET" || method === "HEAD" ? undefined : await request.arrayBuffer(),
      cache: "no-store",
      signal: AbortSignal.timeout(timeoutMs),
    });
    const responseHeaders = new Headers();
    for (const header of ["content-type", "content-disposition", "cache-control", "set-cookie", "x-cleaning-report", "server-timing"]) {
      const value = response.headers.get(header);
      if (value) responseHeaders.set(header, value);
    }
    if (!responseHeaders.has("content-type")) responseHeaders.set("content-type", "application/json");
    return new Response(response.body, { status: response.status, headers: responseHeaders });
  } catch (reason) {
    const timedOut = reason instanceof DOMException && (reason.name === "TimeoutError" || reason.name === "AbortError");
    if (timedOut) return timeoutResponse(method);
    return failure(
      503,
      "The analytics service is waking up or unreachable. Retry in a moment.",
      "backend_unavailable",
    );
  }
}

export const GET = proxyRequest;
export const POST = proxyRequest;
export const PUT = proxyRequest;
export const DELETE = proxyRequest;
