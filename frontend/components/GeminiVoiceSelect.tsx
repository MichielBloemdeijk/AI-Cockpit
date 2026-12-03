"use client";

import { useEffect, useRef, useState } from "react";
import { Play } from "lucide-react";

type GeminiVoice = { name: string; style: string; sample: string };

/** Gemini Live's voices with Google's style labels; choosing one plays its recorded sample (plan 24). */
export function GeminiVoiceSelect({ value, disabled, onChange }: {
  value: string;
  disabled?: boolean;
  onChange: (voice: string) => void;
}) {
  const [voices, setVoices] = useState<GeminiVoice[]>([]);
  const player = useRef<HTMLAudioElement | null>(null);

  useEffect(() => {
    fetch("/voices/gemini/manifest.json")
      .then((response) => response.json())
      .then((manifest: { voices: GeminiVoice[] }) =>
        setVoices([...manifest.voices].sort((a, b) => a.name.localeCompare(b.name))))
      .catch(() => {});
  }, []);

  const play = (name: string) => {
    const voice = voices.find((item) => item.name === name);
    if (!voice) return;
    player.current?.pause();
    player.current = new Audio(voice.sample);
    void player.current.play().catch(() => {});
  };

  const options = voices.some((voice) => voice.name === value) ? voices : [{ name: value, style: "", sample: "" }, ...voices];
  return (
    <span className="flex items-center gap-2">
      <button
        type="button"
        aria-label={`Play a sample of ${value}`}
        disabled={disabled || !voices.length}
        onClick={() => play(value)}
        className="flex h-12 w-12 items-center justify-center rounded-xl border border-zinc-700 bg-zinc-900 text-zinc-300"
      >
        <Play size={16} />
      </button>
      <select
        aria-label="Gemini voice"
        value={value}
        disabled={disabled}
        onChange={(event) => { onChange(event.target.value); play(event.target.value); }}
        className="min-h-12 rounded-xl border border-zinc-700 bg-zinc-900 px-3"
      >
        {options.map((voice) => (
          <option key={voice.name} value={voice.name}>{voice.style ? `${voice.name} · ${voice.style.toLowerCase()}` : voice.name}</option>
        ))}
      </select>
    </span>
  );
}
