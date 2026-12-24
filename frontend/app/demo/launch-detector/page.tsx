"use client";

import { useState, useRef } from "react";
import Image from "next/image";
import type { LaunchAnalysisRequest } from "@/lib/api/launch";
import {
  LAUNCH_SAMPLE_DATA_NOTE,
  LAUNCH_SAMPLE_DATA_TITLE,
  LAUNCH_SIMULATE_LABEL,
  LAUNCH_SOURCES_NOTE,
  isLaunchFormComplete,
  launchFormError,
  launchThreatLabel,
} from "@/lib/domain/launch-detector";
import { useLaunchDetector } from "@/lib/hooks/use-launch-detector";
import { LAUNCH_AGENTS, THOUGHT_LABELS, THREAT_STYLES } from "./constants";
import type { LaunchAgent } from "./types";

export default function LaunchDetectorDemo() {
  const [competitor, setCompetitor] = useState("Apple");
  const [yourProduct, setYourProduct] = useState("Galaxy S24");
  const [simulateLaunch, setSimulateLaunch] = useState(true);
  const [imageFile, setImageFile] = useState<File | null>(null);
  const [imagePreview, setImagePreview] = useState<string | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  // The run of the dashboard's Launch Detector: signed in, and a refused run says why. The page
  // asked with a fetch() of its own, without credentials, and showed nothing (BUG-714).
  const { outputs, activeAgent, threatLevel, isUnconfirmed, isSimulated, isRunning, error, run, stop } =
    useLaunchDetector();

  const request: LaunchAnalysisRequest = { competitor, yourProduct, simulateLaunch, image: imageFile };
  const formError = launchFormError(request);
  const canRun = isLaunchFormComplete(request) && formError === null;
  const failure = formError ?? error;

  const handleImageChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (file) {
      setImageFile(file);
      const reader = new FileReader();
      reader.onloadend = () => setImagePreview(reader.result as string);
      reader.readAsDataURL(file);
    }
  };

  const clearImage = () => {
    setImageFile(null);
    setImagePreview(null);
    if (fileInputRef.current) fileInputRef.current.value = "";
  };

  const threatStyle = threatLevel ? THREAT_STYLES[threatLevel] || THREAT_STYLES.medium : null;

  return (
    <div className="min-h-screen bg-gray-950 text-white p-8">
      <div className="max-w-4xl mx-auto">
        <div className="flex items-center justify-between mb-2">
          <h1 className="text-3xl font-bold">Launch Detector</h1>
          <a
            href="/demo"
            className="text-sm text-gray-400 hover:text-white transition-colors"
          >
            ← Back to Demo Hub
          </a>
        </div>
        <p className="text-gray-400 mb-2">AI-powered competitor product launch detection</p>
        <p className="text-sm text-gray-500 mb-8">{LAUNCH_SOURCES_NOTE}</p>

        {/* Controls */}
        <div className="bg-gray-900 rounded-lg p-6 mb-8">
          <div className="grid grid-cols-2 gap-4 mb-4">
            <div>
              <label className="block text-sm text-gray-400 mb-2">Competitor Name</label>
              <input
                type="text"
                value={competitor}
                onChange={(e) => setCompetitor(e.target.value)}
                className="w-full bg-gray-800 border border-gray-700 rounded px-4 py-2 text-white placeholder-gray-500 focus:border-blue-500 focus:outline-none"
                disabled={isRunning}
              />
            </div>
            <div>
              <label className="block text-sm text-gray-400 mb-2">Your Product</label>
              <input
                type="text"
                value={yourProduct}
                onChange={(e) => setYourProduct(e.target.value)}
                className="w-full bg-gray-800 border border-gray-700 rounded px-4 py-2 text-white placeholder-gray-500 focus:border-blue-500 focus:outline-none"
                disabled={isRunning}
              />
            </div>
          </div>

          {/* Image Upload */}
          <div className="mb-4">
            <label className="block text-sm text-gray-400 mb-2">Product Screenshot (optional)</label>
            <div className="flex gap-4 items-start">
              <div className="flex-1">
                <input
                  ref={fileInputRef}
                  type="file"
                  accept="image/png,image/jpeg,image/webp,image/gif"
                  onChange={handleImageChange}
                  className="w-full bg-gray-800 border border-gray-700 rounded px-4 py-2 text-sm text-white"
                  disabled={isRunning}
                />
              </div>
              {imagePreview && (
                <div className="relative h-20 w-20 shrink-0">
                  <Image
                    src={imagePreview}
                    alt="Preview"
                    fill
                    className="object-cover rounded border border-gray-700"
                    unoptimized
                  />
                  <button
                    onClick={clearImage}
                    className="absolute -top-2 -right-2 bg-red-600 hover:bg-red-700 rounded-full w-5 h-5 text-xs z-10 transition-colors"
                    disabled={isRunning}
                  >
                    ✕
                  </button>
                </div>
              )}
            </div>
          </div>

          <div className="flex gap-4 items-center">
            <label className="flex items-center gap-2 cursor-pointer">
              <input
                type="checkbox"
                checked={simulateLaunch}
                onChange={(e) => setSimulateLaunch(e.target.checked)}
                disabled={isRunning}
                className="w-4 h-4"
              />
              <span className="text-sm text-gray-400">{LAUNCH_SIMULATE_LABEL}</span>
            </label>
            <div className="flex-1" />
            <button
              onClick={isRunning ? stop : () => run(request)}
              disabled={!isRunning && !canRun}
              className={`px-6 py-2 rounded font-medium disabled:opacity-50 disabled:cursor-not-allowed ${
                isRunning
                  ? "bg-red-600 hover:bg-red-700"
                  : "bg-blue-600 hover:bg-blue-700"
              }`}
            >
              {isRunning ? "Stop" : "Detect Launch"}
            </button>
          </div>
        </div>

        {failure && (
          <div
            role="alert"
            className="mb-8 rounded-lg border border-red-800 bg-red-950/50 px-4 py-3 text-sm text-red-300"
          >
            {failure}
          </div>
        )}

        {/* A simulated run (ticked at first on this demo page): its posts are made up (BUG-545) */}
        {isSimulated && (
          <aside
            aria-label={LAUNCH_SAMPLE_DATA_TITLE}
            className="mb-8 rounded-lg border border-amber-500/50 bg-amber-500/10 px-4 py-3 text-sm"
          >
            <p className="font-semibold text-amber-400">{LAUNCH_SAMPLE_DATA_TITLE}</p>
            <p className="mt-1 text-gray-400">{LAUNCH_SAMPLE_DATA_NOTE}</p>
          </aside>
        )}

        {/* Agent Cards */}
        <div className="grid grid-cols-3 gap-4 mb-8">
          {(Object.keys(LAUNCH_AGENTS) as LaunchAgent[]).map((key) => {
            const agent = LAUNCH_AGENTS[key];
            const isActive = activeAgent === key;
            return (
              <div
                key={key}
                className={`p-4 rounded-lg border-2 transition-all ${
                  isActive
                    ? `${agent.borderActive} ${agent.bgActive}`
                    : "border-gray-800 bg-gray-900"
                }`}
              >
                <div className="flex items-center gap-2">
                  <span className="font-medium text-white">{agent.name}</span>
                  {isActive && (
                    <span className="relative flex h-2 w-2">
                      <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-blue-400 opacity-75" />
                      <span className="relative inline-flex h-2 w-2 rounded-full bg-blue-500" />
                    </span>
                  )}
                </div>
                <div className="text-sm text-gray-500">{agent.description}</div>
              </div>
            );
          })}
        </div>

        {/* Threat Level Badge */}
        {threatLevel && threatStyle && (
          <div className={`mb-4 p-4 rounded-lg border ${threatStyle.bg} ${threatStyle.border}`}>
            <span className="text-sm text-gray-400">{launchThreatLabel({ isSimulated, isUnconfirmed })}</span>
            <span className={`font-bold ${threatStyle.text} uppercase`}>
              {threatLevel}
            </span>
          </div>
        )}

        {/* Output Stream */}
        <div className="bg-gray-900 rounded-lg p-6 min-h-100">
          <h2 className="text-lg font-semibold mb-4">Analysis Stream</h2>
          {outputs.length === 0 ? (
            <p className="text-gray-500">Run analysis to detect competitor launches...</p>
          ) : (
            <div className="space-y-2 font-mono text-sm">
              {outputs.map((o, i) => {
                const agentInfo = LAUNCH_AGENTS[o.agent];
                const thought = o.thoughtType ? THOUGHT_LABELS[o.thoughtType] : null;
                return (
                  <div key={i} className="flex gap-2">
                    <span className={`${agentInfo.labelColor} font-semibold shrink-0`}>
                      [{agentInfo.name.split(" ")[0]}]
                    </span>
                    {thought && (
                      <span className={`${thought.color} shrink-0`}>[{thought.label}]</span>
                    )}
                    <span className="text-gray-300">{o.content}</span>
                  </div>
                );
              })}
            </div>
          )}
        </div>

        {/* Footer */}
        <div className="mt-12 text-center text-sm text-gray-500">
          <p>GetActualPrice.com | Google Gemini API Developer Competition • February 2026</p>
        </div>
      </div>
    </div>
  );
}



