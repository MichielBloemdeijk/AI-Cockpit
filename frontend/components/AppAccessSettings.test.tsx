// @vitest-environment jsdom
import React, { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import { AppAccessSettings } from "./AppAccessSettings";

const api = vi.hoisted(() => ({ getAppAccess: vi.fn(), startAppSignIn: vi.fn() }));
vi.mock("@/lib/app-platform", () => api);
(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const overview = { google: { client_configured: true, redirect_uri: "https://jarvis.test/api/app-oauth/callback", redirect_error: null },
  apps: [{ slug: "mail", title: "Mail", missing: [], secrets: [], oauth: { connection: null }, external_functions: [] }] };
const signInUrl = "https://accounts.google.com/o/oauth2/v2/auth?state=signed";

afterEach(() => vi.unstubAllGlobals());

async function connect(userAgent: string) {
  api.getAppAccess.mockResolvedValue(overview);
  api.startAppSignIn.mockResolvedValue({ url: signInUrl });
  vi.spyOn(navigator, "userAgent", "get").mockReturnValue(userAgent);
  const assign = vi.fn();
  vi.stubGlobal("location", { ...window.location, assign });
  const open = vi.spyOn(window, "open").mockReturnValue(null);
  const container = document.createElement("div");
  const root = createRoot(container);
  await act(async () => { root.render(<AppAccessSettings />); });
  const button = [...container.querySelectorAll("button")].find(item => item.textContent === "Connect Google")!;
  await act(async () => { button.click(); });
  await act(async () => root.unmount());
  return { assign, open };
}

it("sends the phone to its browser by navigating, since the Jarvis app opens no window after the tap", async () => {
  const { assign, open } = await connect("Mozilla/5.0 (Linux; Android 17) Chrome/140 Mobile JarvisPhone/1");
  expect(assign).toHaveBeenCalledWith(signInUrl);
  expect(open).not.toHaveBeenCalled();
});

it("opens Google's sign-in in a new tab in a normal browser", async () => {
  const { assign, open } = await connect("Mozilla/5.0 (Windows NT 10.0) Chrome/140");
  expect(open).toHaveBeenCalledWith(signInUrl, "_blank", "noopener");
  expect(assign).not.toHaveBeenCalled();
});
