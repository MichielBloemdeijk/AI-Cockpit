"use client";

import { useEffect, useRef, useState } from "react";
import { Camera, FolderOpen, Keyboard, Lightbulb, X } from "lucide-react";
import {
  capturePhoto, createDecoder, typedCode, type DeviceRequest, type ScanResult,
} from "@/lib/device";

const SCAN_EVERY_MS = 200;
const SCAN_SIDE = 1280;

/**
 * The camera or file picker an app asked for (plan 20). Resolves once: with the scanned code, the photo,
 * the picked files, or null when the owner cancels.
 */
export function DeviceSheet({ request, appTitle, onDone }: {
  request: DeviceRequest;
  appTitle: string;
  onDone: (result: unknown) => void;
}) {
  const videoRef = useRef<HTMLVideoElement>(null);
  const pickRef = useRef<HTMLInputElement>(null);
  const doneRef = useRef(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [typing, setTypingState] = useState(false);
  // Once the owner chooses to type the code, the camera stops scanning.
  const typingRef = useRef(false);
  const setTyping = (value: boolean) => { typingRef.current = value; setTypingState(value); };
  const [typed, setTyped] = useState("");
  const [torch, setTorch] = useState<{ on: boolean; track: MediaStreamTrack } | null>(null);
  const [ready, setReady] = useState(false);

  const finish = (result: unknown) => {
    if (doneRef.current) return;
    doneRef.current = true;
    onDone(result);
  };

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => { if (event.key === "Escape") finish(null); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
    // finish is stable for the sheet's lifetime.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    // Leaving the system picker without a choice closes the sheet too (React has no onCancel for inputs).
    const input = pickRef.current;
    const onCancel = () => finish(null);
    input?.addEventListener("cancel", onCancel);
    return () => input?.removeEventListener("cancel", onCancel);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (request.kind === "pick") return;
    let stream: MediaStream | null = null;
    let timer: number | undefined;
    let stopped = false;
    const facing = request.kind === "photo" ? request.facing : "environment";
    (async () => {
      try {
        stream = await navigator.mediaDevices.getUserMedia({
          video: { facingMode: { ideal: facing }, width: { ideal: 1920 }, height: { ideal: 1080 } }, audio: false,
        });
      } catch (cause) {
        setProblem(cause instanceof Error && cause.name === "NotAllowedError"
          ? "Camera access was refused." : "No camera is available here.");
        if (request.kind === "scan") setTyping(true);
        return;
      }
      if (stopped) { stream.getTracks().forEach((track) => track.stop()); return; }
      const video = videoRef.current;
      if (!video) return;
      video.srcObject = stream;
      await video.play().catch(() => undefined);
      setReady(true);
      const [track] = stream.getVideoTracks();
      const capabilities = (track.getCapabilities?.() ?? {}) as { torch?: boolean };
      if (capabilities.torch) setTorch({ on: false, track });
      if (request.kind !== "scan") return;
      const decoder = await createDecoder(request.formats);
      const canvas = document.createElement("canvas");
      const tick = async () => {
        if (stopped || doneRef.current) return;
        if (video.videoWidth && !typingRef.current) {
          const scale = Math.min(1, SCAN_SIDE / Math.max(video.videoWidth, video.videoHeight));
          canvas.width = Math.round(video.videoWidth * scale);
          canvas.height = Math.round(video.videoHeight * scale);
          canvas.getContext("2d", { willReadFrequently: true })?.drawImage(video, 0, 0, canvas.width, canvas.height);
          const found: ScanResult | null = await decoder.decode(canvas).catch(() => null);
          if (found) { finish(found); return; }
        }
        timer = window.setTimeout(tick, SCAN_EVERY_MS);
      };
      void tick();
    })();
    return () => {
      stopped = true;
      window.clearTimeout(timer);
      stream?.getTracks().forEach((track) => track.stop());
    };
    // One sheet serves one request.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const title = request.kind === "scan" ? "Scan a barcode" : request.kind === "photo" ? "Take a photo" : "Choose files";

  return (
    <div role="dialog" aria-modal="true" aria-label={`${title} for ${appTitle}`}
      className="fixed inset-0 z-50 flex flex-col bg-black text-zinc-100">
      <div className="flex items-center gap-3 px-4 py-3">
        <span className="flex-1 text-sm font-medium">{title}<span className="text-zinc-500"> · {appTitle}</span></span>
        {torch && (
          <button type="button" aria-label="Light" aria-pressed={torch.on}
            className={`rounded-full p-2 ${torch.on ? "bg-amber-400 text-black" : "bg-zinc-800"}`}
            onClick={() => {
              const on = !torch.on;
              void torch.track.applyConstraints({ advanced: [{ torch: on } as MediaTrackConstraintSet] })
                .then(() => setTorch({ ...torch, on })).catch(() => undefined);
            }}>
            <Lightbulb size={18} />
          </button>
        )}
        <button type="button" aria-label="Cancel" className="rounded-full bg-zinc-800 p-2" onClick={() => finish(null)}>
          <X size={18} />
        </button>
      </div>

      {request.kind === "pick" ? (
        <div className="flex flex-1 items-center justify-center p-6">
          <button type="button" className="flex items-center gap-2 rounded-2xl bg-zinc-100 px-5 py-3 text-sm font-medium text-zinc-900"
            onClick={() => pickRef.current?.click()}>
            <FolderOpen size={18} /> {request.multiple ? "Choose photos or files" : "Choose a photo or file"}
          </button>
          <input ref={pickRef} type="file" hidden accept={request.accept} multiple={request.multiple}
            onChange={(event) => finish(Array.from(event.currentTarget.files ?? []))} />
        </div>
      ) : (
        <div className="relative flex min-h-0 flex-1 items-center justify-center overflow-hidden">
          {/* Hidden until it plays: the Android WebView shows a placeholder before that. */}
          <video ref={videoRef} playsInline muted className={`h-full w-full object-cover ${ready ? "" : "invisible"}`} />
          {request.kind === "scan" && ready && (
            <div aria-hidden className="pointer-events-none absolute h-40 w-72 max-w-[80%] rounded-2xl border-2 border-white/80" />
          )}
          {problem && (
            <div className="absolute inset-x-4 top-4 rounded-xl bg-zinc-900/90 px-4 py-3 text-sm text-zinc-200">{problem}</div>
          )}
        </div>
      )}

      {request.kind === "scan" && (
        <div className="px-4 pb-6 pt-3">
          {typing ? (
            <form className="flex gap-2" onSubmit={(event) => {
              event.preventDefault();
              const result = typedCode(typed);
              if (result) finish(result);
            }}>
              <input autoFocus inputMode="numeric" value={typed} onChange={(event) => setTyped(event.target.value)}
                placeholder="Code under the barcode" aria-label="Barcode number"
                className="min-w-0 flex-1 rounded-xl bg-zinc-800 px-3 py-2 text-sm outline-none" />
              <button type="submit" className="rounded-xl bg-zinc-100 px-4 py-2 text-sm font-medium text-zinc-900">Use</button>
            </form>
          ) : (
            <button type="button" className="mx-auto flex items-center gap-2 text-sm text-zinc-300" onClick={() => setTyping(true)}>
              <Keyboard size={16} /> Type the code
            </button>
          )}
        </div>
      )}
      {request.kind === "photo" && (
        <div className="flex items-center justify-center gap-6 px-4 pb-8 pt-3">
          <button type="button" aria-label="Take photo" disabled={!ready}
            className="flex h-16 w-16 items-center justify-center rounded-full bg-white text-zinc-900 disabled:opacity-40"
            onClick={() => {
              const video = videoRef.current;
              if (video) void capturePhoto(video, request.maxSide).then(finish, () => setProblem("The photo failed; try again."));
            }}>
            <Camera size={26} />
          </button>
        </div>
      )}
    </div>
  );
}
