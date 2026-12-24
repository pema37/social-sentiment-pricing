"use client";

// BUG-544 (2026-12-21): the Crisis Detector analyses the selected product's stored sentiment,
// not made-up data. The page arranges components: the run is useCrisisDetector
// (crisisApi.streamAnalysis); a product with too few mentions gets the server's notice.

import { CrisisDetectorForm } from "@/components/features/alerts/crisis/CrisisDetectorForm";
import {
  CrisisAgentCards,
  CrisisAnalysisStream,
  CrisisDetectorError,
  CrisisDetectorHeader,
  CrisisDetectorNotice,
} from "@/components/features/alerts/crisis/CrisisDetectorPanels";
import { useCrisisDetector } from "@/lib/hooks/use-crisis-detector";

export default function CrisisDetectorPage() {
  const { outputs, activeAgent, isRunning, error, notice, run, stop } = useCrisisDetector();

  return (
    <div className="space-y-6">
      <CrisisDetectorHeader />
      <CrisisDetectorForm isRunning={isRunning} onRun={run} onStop={stop} />
      <CrisisDetectorError message={error} />
      <CrisisDetectorNotice message={notice} />
      <CrisisAgentCards activeAgent={activeAgent} />
      <CrisisAnalysisStream outputs={outputs} />
    </div>
  );
}
