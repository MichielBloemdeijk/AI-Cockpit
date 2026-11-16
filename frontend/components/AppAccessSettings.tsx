"use client";

import { useCallback, useEffect, useState } from "react";
import { KeyRound } from "lucide-react";
import {
  deleteAppSecret, disconnectApp, getAppAccess, removeBrowserSite, setAppPermission, setAppSecret, setGoogleClient,
  startAppSignIn,
  type AppAccess, type AppAccessOverview, type AppPermissionMode,
} from "@/lib/app-platform";

const modes: { value: AppPermissionMode; label: string }[] = [
  { value: "ask_first", label: "Ask first" }, { value: "allow", label: "Allow" }, { value: "disabled", label: "Disabled" },
];
const field = "min-w-0 flex-1 rounded border border-zinc-700 bg-zinc-950 px-2 py-1.5 text-sm";
const button = "rounded bg-blue-600 px-3 py-1.5 text-sm text-white disabled:opacity-40";

type Act = (work: () => Promise<unknown>, done: string) => Promise<void>;

/** Secrets, account sign-ins and permissions the installed apps need; a saved value is never shown again. */
export function AppAccessSettings() {
  const [overview, setOverview] = useState<AppAccessOverview | null>(null);
  const [status, setStatus] = useState("");
  const refresh = useCallback(
    () => getAppAccess().then(setOverview).catch(() => setStatus("Unable to load app access.")), []);
  useEffect(() => { void refresh(); }, [refresh]);
  const act: Act = async (work, done) => {
    try { await work(); setStatus(done); await refresh(); }
    catch (error) { setStatus(error instanceof Error ? error.message : "That did not work."); }
  };
  if (!overview) return null;
  return <section>
    <h2 className="mb-3 flex items-center gap-2 text-sm font-semibold text-zinc-300"><KeyRound size={15} />App access</h2>
    <div className="space-y-3 rounded-xl border border-zinc-700 bg-zinc-800 p-4 text-sm text-zinc-200">
      <GoogleClient overview={overview} act={act} />
      {overview.apps.map(item =>
        <AppRow key={item.slug} item={item} act={act} googleReady={overview.google.client_configured} />)}
      <BrowserSites sites={overview.browser_sites ?? []} act={act} />
      <p role="status" className="text-xs text-zinc-400">{status}</p>
    </div>
  </section>;
}

/** Sites where a worker's browser may submit (send, book, post) without asking first. */
function BrowserSites({ sites, act }: { sites: AppAccessOverview["browser_sites"]; act: Act }) {
  return <div className="space-y-2 border-t border-zinc-700 pt-3">
    <div className="font-medium">Browser: always allowed</div>
    {sites.length ? sites.map(({ site }) => <div key={site} className="flex items-center justify-between gap-2">
      <span className="text-xs">{site}</span>
      <button className="text-xs text-zinc-400 underline"
        onClick={() => void act(() => removeBrowserSite(site), `${site} asks first again.`)}>Remove</button>
    </div>) : <p className="text-xs text-zinc-400">None yet. A worker asks before it submits on a site; answer
      &ldquo;Always for this site&rdquo; to add it here.</p>}
  </div>;
}

function GoogleClient({ overview, act }: { overview: AppAccessOverview; act: Act }) {
  const [id, setId] = useState("");
  const [secret, setSecret] = useState("");
  const { client_configured, redirect_uri, redirect_error } = overview.google;
  return <div className="space-y-2">
    <div className="font-medium">
      Google OAuth client {client_configured && <span className="text-xs text-emerald-400">set</span>}
    </div>
    <p className="text-xs text-zinc-400">
      A Web application client in Google Cloud Console (APIs &amp; Services, Credentials) with this authorized
      redirect URI: {redirect_uri ? <code className="break-all text-zinc-200">{redirect_uri}</code>
        : <span className="text-amber-300">{redirect_error}</span>}
    </p>
    <div className="flex flex-wrap gap-2">
      <input className={field} placeholder="Client ID" value={id} onChange={event => setId(event.target.value)} />
      <input className={field} type="password" placeholder="Client secret" value={secret}
        onChange={event => setSecret(event.target.value)} />
      <button className={button} disabled={!id || !secret} onClick={() => void act(async () => {
        await setGoogleClient(id, secret);
        setId("");
        setSecret("");
      }, "Google client saved.")}>{client_configured ? "Replace" : "Save"}</button>
    </div>
  </div>;
}

function AppRow({ item, act, googleReady }: { item: AppAccess; act: Act; googleReady: boolean }) {
  const [values, setValues] = useState<Record<string, string>>({});
  const connection = item.oauth?.connection;
  const signIn = async () => {
    // Google refuses sign-in inside an embedded WebView, so it opens in the browser. The Jarvis
    // app sends any outside address to the phone's browser, but opens no window once the tap is
    // past (this awaits the server), so the phone navigates instead.
    const { url } = await startAppSignIn(item.slug);
    if (navigator.userAgent.includes(" JarvisPhone/")) window.location.assign(url);
    else window.open(url, "_blank", "noopener");
  };
  return <div className="space-y-2 border-t border-zinc-700 pt-3">
    <div className="flex items-center justify-between gap-2">
      <span className="font-medium">{item.title}</span>
      {item.missing.length > 0 && <span className="text-xs text-amber-300">Needs {item.missing.join(", ")}</span>}
    </div>
    {item.secrets.map(secret => <div key={secret.name} className="flex flex-wrap items-center gap-2">
      <span className="w-32 shrink-0 font-mono text-xs">{secret.name}</span>
      <input className={field} type="password" placeholder={secret.set ? "Set; type to replace" : "Not set"}
        value={values[secret.name] ?? ""}
        onChange={event => setValues({ ...values, [secret.name]: event.target.value })} />
      <button className={button} disabled={!values[secret.name]} onClick={() => void act(async () => {
        await setAppSecret(item.slug, secret.name, values[secret.name]);
        setValues({ ...values, [secret.name]: "" });
      }, `${secret.name} saved.`)}>Save</button>
      {secret.set && <button className="text-xs text-zinc-400 underline"
        onClick={() => void act(() => deleteAppSecret(item.slug, secret.name), `${secret.name} deleted.`)}>Delete</button>}
    </div>)}
    {item.oauth && <div className="flex flex-wrap items-center gap-2">
      <span className="flex-1 text-xs text-zinc-400">
        Google: {connection
          ? `${connection.account || "connected"}${connection.status === "needs_sign_in" ? " (sign in again)" : ""}`
          : "not connected"}
      </span>
      <button className={button} disabled={!googleReady}
        onClick={() => void act(signIn, "Approve access in the browser tab that opened, then come back.")}>
        {connection ? "Sign in again" : "Connect Google"}</button>
      {connection && <button className="text-xs text-zinc-400 underline"
        onClick={() => void act(() => disconnectApp(item.slug), "Disconnected.")}>Disconnect</button>}
    </div>}
    {item.external_functions.map(fn => <label key={fn.function} className="flex flex-wrap items-center gap-2">
      <span className="flex-1 text-xs"><span className="font-mono">{fn.function}</span>{" "}
        <span className="text-zinc-400">{fn.does}</span></span>
      <select className="rounded border border-zinc-700 bg-zinc-950 px-2 py-1 text-sm" value={fn.mode}
        onChange={event => void act(
          () => setAppPermission(item.slug, fn.function, event.target.value as AppPermissionMode), "Permission saved.")}>
        {modes.map(mode => <option key={mode.value} value={mode.value}>{mode.label}</option>)}
      </select>
    </label>)}
  </div>;
}
