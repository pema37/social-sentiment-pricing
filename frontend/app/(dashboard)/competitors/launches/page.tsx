"use client";

// R9-E (2026-12-16): the page opened the stream itself with fetch() (cookies only, so not
// inside the Shopify admin) and sent every failure to the console. It now arranges components:
// the run is useLaunchDetector (launchApi.streamAnalysis). BUG-545 (2026-12-23): the analysis
// reads real posts, which the first note says; the sample-data note is for a simulated run.

import { LaunchDetectorForm } from "@/components/features/competitors/launches/LaunchDetectorForm";
import {
  LaunchAgentCards,
  LaunchAnalysisStream,
  LaunchDetectorError,
  LaunchDetectorHeader,
  LaunchSampleDataNotice,
  LaunchSourcesNotice,
  LaunchThreatBadge,
} from "@/components/features/competitors/launches/LaunchDetectorPanels";
import { useLaunchDetector } from "@/lib/hooks/use-launch-detector";

export default function LaunchDetectorPage() {
  const { outputs, activeAgent, threatLevel, isUnconfirmed, isSimulated, isRunning, error, run, stop } =
    useLaunchDetector();

  return (
    <div className="space-y-6">
      <LaunchDetectorHeader />
      <LaunchSourcesNotice />
      <LaunchDetectorForm isRunning={isRunning} onRun={run} onStop={stop} />
      <LaunchSampleDataNotice isSimulated={isSimulated} />
      <LaunchDetectorError message={error} />
      <LaunchAgentCards activeAgent={activeAgent} />
      <LaunchThreatBadge level={threatLevel} isSimulated={isSimulated} isUnconfirmed={isUnconfirmed} />
      <LaunchAnalysisStream outputs={outputs} isSimulated={isSimulated} />
    </div>
  );
}
