// @vitest-environment jsdom
import React, { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import SettingsPage from "./page";

const api = vi.hoisted(() => ({
  getAccessSession: vi.fn(), getChatSettings: vi.fn(), getJarvisPreferences: vi.fn(),
  updateChatSettings: vi.fn(), updateJarvisPreferences: vi.fn(),
}));
const push = vi.hoisted(() => ({ inspectPushNotifications: vi.fn(), enablePushNotifications: vi.fn() }));
vi.mock("@/lib/api/auth", () => api);
vi.mock("@/lib/api/conversations", () => api);
vi.mock("@/lib/api/jarvis", () => api);
vi.mock("@/lib/api/knowledge", () => api);
vi.mock("@/lib/api/push", () => api);
vi.mock("@/lib/api/tasks", () => api);
vi.mock("@/lib/push-notifications", () => push);
const appAccess = vi.hoisted(() => ({ getAppAccess: vi.fn() }));
vi.mock("@/lib/app-platform", () => appAccess);
vi.mock("@/components/LinkPhone", () => ({ LinkPhone: () => <div>Owner pairing controls</div> }));
vi.mock("@/components/WorkerToolSettings", () => ({ WorkerToolSettings: () => <div>Owner worker tools</div> }));
vi.mock("next/link", () => ({ default: ({ children, href }: { children: React.ReactNode; href: string }) => <a href={href}>{children}</a> }));
(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

it("shows a retained phone link and app access without requesting or displaying owner-only setup", async () => {
  appAccess.getAppAccess.mockResolvedValue({ google: { client_configured: true, redirect_uri: "https://jarvis.test/api/app-oauth/callback", redirect_error: null },
    apps: [{ slug: "mail", title: "Mail", missing: [], secrets: [], oauth: { connection: null }, external_functions: [] }] });
  api.getAccessSession.mockResolvedValue({ authenticated: true, scope: "device", device: { id: "phone", label: "Sander's phone", paired: true } });
  api.getJarvisPreferences.mockResolvedValue({ voice: "marin", concision: "concise", developer_mode: false });
  const container = document.createElement("div");
  const root = createRoot(container);
  try {
    await act(async () => { root.render(<SettingsPage />); });
    expect(container.textContent).toContain("This phone is linked");
    expect(container.textContent).toContain("Sander's phone");
    expect(container.querySelector('a[href="jarvis://setup"]')).not.toBeNull();
    expect(container.textContent).not.toContain("Owner pairing controls");
    expect(container.textContent).not.toContain("Owner worker tools");
    // Jarvis sends the owner to App access from the phone when an app needs a sign-in or a secret.
    expect(container.textContent).toContain("App access");
    expect(container.textContent).toContain("Connect Google");
    expect(api.getChatSettings).not.toHaveBeenCalled();
    expect(push.inspectPushNotifications).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});
