/**
 * Client for the app platform (docs/jarvis-tasks/13-app-platform.md).
 *
 * Installed apps run in a sandboxed iframe without network access. The SDK in the
 * frame (`/api/app-host/_sdk/cockpit-app.js`) posts requests to this page; the
 * bridge below performs them with a token scoped to that one app and posts the
 * result back.
 */
import { API_BASE as BASE, ApiError, apiRequest, readJsonResponse } from "./api/http";
import { deviceAllowed, deviceRequest, isDeviceMethod, type DeviceMethod, type DeviceRequest } from "./device";

export interface PlatformApp {
  slug: string;
  title: string;
  version: number;
  description: string;
  collections: string[];
  functions: string[];
  /** The app has a file store. */
  files: boolean;
  /** What the app may ask this page for: "camera" (scan, photo) and "files" (pick). */
  device: string[];
  jarvis_summary: string;
  url: string;
}

export interface AppSession extends PlatformApp {
  token: string;
  frame_url: string;
}

export function listPlatformApps(): Promise<PlatformApp[]> {
  return apiRequest("/api/app-platform/apps");
}

/** What an app needs from the owner before it fully works (`GET /api/app-platform/access`). */
export interface AppAccess {
  slug: string;
  title: string;
  secrets: { name: string; set: boolean }[];
  oauth: { provider: "google"; scopes: string[];
    connection: { account: string; scopes: string[]; status: "connected" | "needs_sign_in" } | null } | null;
  external_functions: { function: string; does: string; mode: AppPermissionMode }[];
  missing: string[];
}

export type AppPermissionMode = "allow" | "ask_first" | "disabled";

export interface AppAccessOverview {
  google: { client_configured: boolean; redirect_uri: string | null; redirect_error: string | null };
  apps: AppAccess[];
  /** Sites where a worker's browser submits without asking (the owner answered "Always for this site"). */
  browser_sites: { site: string; allowed_at: string }[];
}

const appPath = (slug: string) => `/api/app-platform/apps/${encodeURIComponent(slug)}`;

export const getAppAccess = () => apiRequest<AppAccessOverview>("/api/app-platform/access");
export const removeBrowserSite = (site: string) =>
  apiRequest<void>(`/api/app-platform/browser-sites/${encodeURIComponent(site)}`, { method: "DELETE" });
export const setGoogleClient = (client_id: string, client_secret: string) =>
  apiRequest<void>("/api/app-platform/google-client", { method: "PUT", body: { client_id, client_secret } });
export const setAppSecret = (slug: string, name: string, value: string) =>
  apiRequest<void>(`${appPath(slug)}/secrets/${encodeURIComponent(name)}`, { method: "PUT", body: { value } });
export const deleteAppSecret = (slug: string, name: string) =>
  apiRequest<void>(`${appPath(slug)}/secrets/${encodeURIComponent(name)}`, { method: "DELETE" });
export const setAppPermission = (slug: string, fn: string, mode: AppPermissionMode) =>
  apiRequest<void>(`${appPath(slug)}/permissions/${encodeURIComponent(fn)}`, { method: "PUT", body: { mode } });
export const startAppSignIn = (slug: string) =>
  apiRequest<{ url: string }>(`${appPath(slug)}/oauth/start`, { method: "POST" });
export const disconnectApp = (slug: string) => apiRequest<void>(`${appPath(slug)}/oauth`, { method: "DELETE" });

export function openAppSession(slug: string): Promise<AppSession> {
  return apiRequest(`/api/app-platform/apps/${encodeURIComponent(slug)}/session`, { method: "POST" });
}

type BridgeRequest = {
  cockpit: "request";
  id: number;
  method: "data.get" | "data.put" | "data.delete" | "data.query" | "data.page"
    | "files.list" | "files.put" | "files.get" | "files.delete" | "functions.call" | "workflows.start"
    | DeviceMethod;
  params: {
    collection?: unknown;
    key?: unknown;
    value?: unknown;
    expectedRevision?: unknown;
    unlessRevision?: unknown;
    waitSeconds?: unknown;
    where?: unknown;
    order?: unknown;
    limit?: unknown;
    cursor?: unknown;
    name?: unknown;
    prefix?: unknown;
    data?: unknown;
    contentType?: unknown;
    input?: unknown;
    workflow?: unknown;
    goal?: unknown;
    requestKey?: unknown;
    formats?: unknown;
    facing?: unknown;
    maxSide?: unknown;
    accept?: unknown;
    multiple?: unknown;
  };
};

/** How one SDK call becomes an HTTP request, and how its response becomes the call's result. */
export interface BridgeHttpRequest {
  url: string;
  init: RequestInit;
  /** A 404 is a null result (a missing record or file), not an error. */
  nullOn404: boolean;
  /** The result is the response body as a Blob (a downloaded file) rather than JSON. */
  blob: boolean;
  /** Picks the result out of the JSON body. */
  result: (body: Record<string, unknown>) => unknown;
}

function segment(value: unknown, name: string): string {
  if (typeof value !== "string" || !value) throw new ApiError("http", `${name} is required`, { status: 400 });
  return encodeURIComponent(value);
}

/** A file name such as "photos/a.jpg", encoded per path segment. */
function filePath(value: unknown): string {
  if (typeof value !== "string" || !value) throw new ApiError("http", "name is required", { status: 400 });
  return value.split("/").map(encodeURIComponent).join("/");
}

const whole = (body: Record<string, unknown>) => body;

/** Build the HTTP request for one SDK call. Exported for tests. */
export function bridgeHttpRequest(slug: string, request: BridgeRequest): BridgeHttpRequest {
  const { params } = request;
  const app = encodeURIComponent(slug);
  const json = (url: string, init: RequestInit, result: BridgeHttpRequest["result"] = whole, nullOn404 = false) =>
    ({ url, init, nullOn404, blob: false, result });
  if (request.method.startsWith("files.")) {
    const files = `${BASE}/api/app-platform/files/${app}`;
    switch (request.method) {
      case "files.list": {
        const query = typeof params.prefix === "string" && params.prefix ? `?prefix=${encodeURIComponent(params.prefix)}` : "";
        return json(`${files}${query}`, { method: "GET" }, (body) => body.files);
      }
      case "files.put": {
        if (!(params.data instanceof Blob)) throw new ApiError("http", "files.put needs a Blob, File or string", { status: 400 });
        const type = typeof params.contentType === "string" && params.contentType ? params.contentType
          : params.data.type || "application/octet-stream";
        return json(`${files}/${filePath(params.name)}`, { method: "PUT", headers: { "Content-Type": type }, body: params.data });
      }
      case "files.get":
        return { url: `${files}/${filePath(params.name)}`, init: { method: "GET" }, nullOn404: true, blob: true, result: whole };
      case "files.delete":
        return json(`${files}/${filePath(params.name)}`, { method: "DELETE" }, (body) => body.deleted);
    }
  }
  if (request.method === "functions.call") {
    return json(`${BASE}/api/app-platform/functions/${app}/${segment(params.name, "name")}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ input: params.input ?? null }),
    }, (body) => {
      if (!body.ok) throw new ApiError("http", String(body.error || "The function failed"), { status: 500 });
      return body.output;
    });
  }
  if (request.method === "workflows.start") {
    return json(`${BASE}/api/app-platform/workflows/${app}/${segment(params.workflow, "workflow")}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ goal: String(params.goal ?? ""), request_key: String(params.requestKey ?? "") }),
    });
  }
  const base = `${BASE}/api/app-platform/data/${app}/${segment(params.collection, "collection")}`;
  switch (request.method) {
    case "data.get": {
      const search = new URLSearchParams();
      if (typeof params.unlessRevision === "number") search.set("unless_revision", String(params.unlessRevision));
      if (typeof params.waitSeconds === "number") search.set("wait_seconds", String(params.waitSeconds));
      const query = search.toString();
      return json(`${base}/${segment(params.key, "key")}${query ? `?${query}` : ""}`, { method: "GET" }, whole, true);
    }
    case "data.put":
      return json(`${base}/${segment(params.key, "key")}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ value: params.value, expected_revision: params.expectedRevision ?? null }),
      });
    case "data.delete": {
      const query = typeof params.expectedRevision === "number" ? `?expected_revision=${params.expectedRevision}` : "";
      return json(`${base}/${segment(params.key, "key")}${query}`, { method: "DELETE" }, (body) => body.deleted);
    }
    case "data.query":
    case "data.page": {
      const search = new URLSearchParams();
      if (params.where && typeof params.where === "object") search.set("where", JSON.stringify(params.where));
      if (typeof params.order === "string") search.set("order", params.order);
      if (typeof params.limit === "number") search.set("limit", String(params.limit));
      if (request.method === "data.page" && typeof params.cursor === "string") search.set("cursor", params.cursor);
      const query = search.toString();
      return json(query ? `${base}?${query}` : base, { method: "GET" },
        request.method === "data.page" ? whole : (body) => body.records);
    }
    default:
      throw new ApiError("http", `Unknown method ${(request as { method: string }).method}`, { status: 400 });
  }
}

/** A record Cockpit opens the app on, from a link such as `/apps/recipes?collection=recipe&key=k`. */
export interface AppTarget {
  collection: string;
  key: string;
}

export function appTarget(search: URLSearchParams): AppTarget | null {
  const collection = search.get("collection");
  const key = search.get("key");
  return collection && key ? { collection, key } : null;
}

export interface AppBridgeOptions {
  session: AppSession;
  frame: () => Window | null;
  renewSession: () => Promise<AppSession>;
  target?: AppTarget | null;
  fetcher?: typeof fetch;
  /** Opens this page's camera or picker sheet; resolves with what the app gets (null when cancelled). */
  device?: (request: DeviceRequest) => Promise<unknown>;
}

export interface AppBridge {
  /** The window `message` handler that serves the app frame. */
  onMessage: (event: MessageEvent) => void;
  /** Open another record in the running app. */
  showTarget: (target: AppTarget | null) => void;
}

/** Serves one app frame: its SDK calls, error reports, record views and targets. */
export function createAppBridge({ session, frame, renewSession, target = null, fetcher = fetch, device }: AppBridgeOptions): AppBridge {
  let current = session;
  let currentTarget = target;
  let ready = false;

  async function authorized(url: string, init: RequestInit): Promise<Response> {
    const send = (token: string) => fetcher(url, {
      ...init,
      credentials: "omit",
      headers: { ...(init.headers as Record<string, string> | undefined), Authorization: `AppPlatform ${token}` },
    });
    const response = await send(current.token);
    if (response.status !== 401) return response;
    current = await renewSession();
    return send(current.token);
  }

  function post(path: string, body: unknown) {
    // Reports help Jarvis (errors to repair, the record on screen); losing one is harmless.
    void authorized(`${BASE}/api/app-platform/apps/${encodeURIComponent(current.slug)}/${path}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }).catch(() => undefined);
  }

  function recordView(view: unknown) {
    const { collection, key } = (view ?? {}) as { collection?: unknown; key?: unknown };
    if (typeof collection === "string" && typeof key === "string" && collection && key) post("views", { collection, key });
  }

  async function perform(request: BridgeRequest): Promise<unknown> {
    if (isDeviceMethod(request.method)) {
      if (!deviceAllowed(request.method, current.device)) {
        throw new ApiError("http", `${current.title} has no "${request.method === "device.pickFiles" ? "files" : "camera"}" device grant in its manifest`, { status: 403 });
      }
      if (!device) throw new ApiError("http", "This page can't use the camera or pick files", { status: 501 });
      return device(deviceRequest(request.method, request.params ?? {}));
    }
    const { url, init, nullOn404, blob, result } = bridgeHttpRequest(current.slug, request);
    const response = await authorized(url, init);
    if (nullOn404 && response.status === 404) return null;
    if (blob && response.ok) return response.blob();
    return result(await readJsonResponse<Record<string, unknown>>(response));
  }

  function onMessage(event: MessageEvent) {
    const target = frame();
    if (!target || event.source !== target || !event.data || typeof event.data !== "object") return;
    const message = event.data as { cockpit?: string };
    if (message.cockpit === "ready") {
      ready = true;
      target.postMessage({ cockpit: "hello", slug: current.slug, title: current.title, version: current.version,
        target: currentTarget }, "*");
      if (currentTarget) recordView(currentTarget);
      return;
    }
    if (message.cockpit === "error") {
      const { message: text, detail } = event.data as { message?: unknown; detail?: unknown };
      post("errors", { message: String(text ?? "").slice(0, 1000), detail: String(detail ?? "").slice(0, 4000) });
      return;
    }
    if (message.cockpit === "viewing") {
      recordView(event.data);
      return;
    }
    if (message.cockpit !== "request") return;
    const request = event.data as BridgeRequest;
    perform(request).then(
      (result) => target.postMessage({ cockpit: "response", id: request.id, ok: true, result }, "*"),
      (error: unknown) => target.postMessage({
        cockpit: "response",
        id: request.id,
        ok: false,
        status: error instanceof ApiError ? error.status ?? 0 : 0,
        error: error instanceof Error ? error.message : "Request failed",
      }, "*"),
    );
  }

  function showTarget(next: AppTarget | null) {
    if (next?.collection === currentTarget?.collection && next?.key === currentTarget?.key) return;
    currentTarget = next;
    const target = frame();
    if (!ready || !target) return;
    target.postMessage({ cockpit: "target", target: next }, "*");
    if (next) recordView(next);
  }

  return { onMessage, showTarget };
}
