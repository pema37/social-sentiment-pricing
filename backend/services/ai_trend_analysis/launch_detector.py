"""
Launch Detector - Multi-Agent Product Launch Detection System

Agents:
1. Scanner Agent - Scans social signals and images for launch indicators
2. Validator Agent - Validates and extracts detailed launch information
3. Assessor Agent - Assesses competitive threat and recommends response

Uses Gemini 3 streaming with multimodal support for image analysis.

Since 2026-12-23 (BUG-545) the signals are posts that strangers wrote (launch_signals.py), so:
  * they, and what an agent made of them, reach the prompts as data (services/prompt_data.py);
  * the scanner's verdict is the model's own (the JSON block it ends with). The launch words in
    its answer decided, and an answer has them when it says that nothing was launched; they
    decide only when there is no verdict to read;
  * a screenshot is read together with the posts, which the scanner left out then;
  * what the validator finds unlikely to be a launch is not assessed, a launch it does not confirm
    is assessed as unconfirmed (`launch_confirmed` in the assessor's metadata), and an assessment
    without a threat level says so: it was "medium".
"""

import json
import math
import re
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from core.logging import get_logger
from services.ai_trend_analysis.ai_clients import (
    DEFAULT_MODEL,
    ThoughtType,
    ai_clients,
)
from services.prompt_data import as_data

logger = get_logger(__name__)

# The scanner's verdict, asked for at the end of both of its prompts.
_SCANNER_VERDICT = """End with a structured JSON block:
```json
{
  "launch_detected": true/false,
  "confidence": 0-100
}
```
"confidence" is how likely it is, from 0 to 100, that the competitor is launching a product now or has just launched one. An old product, a rumour about someone else or a post that only mentions the competitor is no launch."""

# A fenced block of a model's answer. The last one may lack its closing fence (an answer that was cut).
_FENCED_BLOCK = re.compile(r"```(?:json)?\s*(.*?)(?:```|\Z)", re.DOTALL | re.IGNORECASE)


def _json_block(response: str) -> dict | None:
    """The JSON object in the last fenced block of a model's answer that holds one, or None."""
    for block in reversed(_FENCED_BLOCK.findall(response)):
        try:
            value = json.loads(block.strip())
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


def _percent(value: object) -> float:
    """A model's 0-100 as a number in that range ("85%" is 85); 0 for anything that is no number."""
    if isinstance(value, bool):
        return 0.0
    try:
        number = float(value.strip().rstrip("%") if isinstance(value, str) else value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return min(100.0, max(0.0, number)) if math.isfinite(number) else 0.0


class LaunchAgent(StrEnum):
    """The three agents in our launch detection system."""

    SCANNER = "scanner"
    VALIDATOR = "validator"
    ASSESSOR = "assessor"


class ThreatLevel(StrEnum):
    """Threat levels for competitive launches."""

    NONE = "none"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class LaunchType(StrEnum):
    """Types of product launches detected."""

    NEW_PRODUCT = "new_product"
    MAJOR_UPDATE = "major_update"
    REBRAND = "rebrand"
    EXPANSION = "expansion"
    PRICING_CHANGE = "pricing_change"
    UNKNOWN = "unknown"


@dataclass
class LaunchMessage:
    """A message from an agent during launch analysis."""

    agent: LaunchAgent
    thought_type: ThoughtType | None
    content: str
    is_final: bool = False
    metadata: dict = field(default_factory=dict)


@dataclass
class LaunchSignal:
    """A signal indicating potential product launch."""

    source: str  # twitter, reddit, screenshot, news, press_release
    content: str  # text content or image description
    url: str | None = None
    timestamp: datetime | None = None
    engagement: int = 0  # likes, shares, comments
    author: str | None = None
    image_data: bytes | None = None
    image_type: str = "png"


@dataclass
class LaunchAlert:
    """Final launch alert from the system."""

    is_launch: bool
    launch_type: LaunchType
    threat_level: ThreatLevel
    confidence: float
    product_name: str
    competitor_name: str
    summary: str
    key_features: list[str] = field(default_factory=list)
    target_market: str = "unknown"
    estimated_price: str | None = None
    launch_date: str | None = None
    recommended_actions: list[str] = field(default_factory=list)
    urgency: str = "monitor"
    sources: list[str] = field(default_factory=list)


class LaunchDetector:
    """
    Orchestrates multi-agent product launch detection and analysis.

    Flow:
    1. Scanner Agent analyzes signals (text/images) for launch indicators
    2. Validator Agent confirms launch and extracts detailed information
    3. Assessor Agent evaluates competitive threat and recommends response

    All agents stream their "thinking" in real-time.
    """

    def __init__(self):
        self.model = DEFAULT_MODEL

        # Detection thresholds
        self.min_confidence = 0.3  # Minimum confidence to proceed to validation
        self.min_signals = 1  # Minimum signals needed for analysis
        # What the validator does not confirm and finds less likely than this (0-100) is not assessed
        self.min_likelihood = 30

        # Launch indicator keywords
        self.launch_keywords = [
            "new product",
            "launching",
            "announcing",
            "introducing",
            "released",
            "unveiled",
            "debuting",
            "available now",
            "coming soon",
            "pre-order",
            "just dropped",
            "brand new",
        ]

    # =========================================================================
    # SCANNER AGENT - Detect launch signals from images/text
    # =========================================================================

    async def run_scanner_agent(
        self,
        signals: list[LaunchSignal],
        competitor_name: str,
        image_data: bytes | None = None,
        image_type: str = "png",
    ) -> AsyncGenerator[LaunchMessage]:
        """
        Scanner Agent: Analyzes signals for product launch indicators.

        Handles both text signals and image analysis (multimodal).
        """
        yield LaunchMessage(
            agent=LaunchAgent.SCANNER,
            thought_type=ThoughtType.OBSERVATION,
            content=f"🔍 Scanner Agent activated. Analyzing {len(signals)} signals for {competitor_name}...",
        )

        # An image is read in one call, together with the signals
        if image_data:
            async for msg in self._analyze_image(image_data, image_type, competitor_name, signals):
                yield msg
            return

        # Prepare signal summary for Gemini
        signal_summary = self._prepare_signal_summary(signals)

        scanner_prompt = f"""You are a competitive intelligence scanner detecting product launches.

COMPETITOR: {competitor_name}
TOTAL SIGNALS: {len(signals)}

SIGNALS TO ANALYZE:
{as_data(signal_summary)}

Your task is to identify product launch indicators:

1. OBSERVATION: What do these signals tell us about {competitor_name}'s activities?
2. ANALYSIS: Are there any explicit launch announcements?
3. ANALYSIS: What implicit signals suggest a new product (increased buzz, teaser content, etc.)?
4. ANALYSIS: Which platforms show the strongest launch signals?
5. HYPOTHESIS: If there is a launch, what type of product might it be?
6. DECISION: Is there sufficient evidence of a product launch? Rate confidence 0-100%.

Look for:
- Direct announcements ("We're launching...", "Introducing...")
- Teaser campaigns or countdowns
- Unusual engagement spikes
- Press release language
- Product comparisons or competitive mentions

Be specific about which signals support your conclusions.

{_SCANNER_VERDICT}"""

        full_response, failed = "", False
        async for chunk in ai_clients.stream_gemini3(scanner_prompt, model=self.model):
            if chunk.is_final:
                failed = bool(chunk.text)
            elif chunk.text:
                full_response += chunk.text
                yield LaunchMessage(
                    agent=LaunchAgent.SCANNER,
                    thought_type=chunk.thought_type or ThoughtType.OBSERVATION,
                    content=chunk.text,
                )

        if failed or not full_response.strip():
            yield self._no_answer(LaunchAgent.SCANNER)
            return

        # Analyze response for launch detection
        launch_detected, confidence = self._analyze_scanner_response(full_response, signals)

        status = "🚨 LAUNCH SIGNALS DETECTED" if launch_detected else "✅ No launch indicators"

        yield LaunchMessage(
            agent=LaunchAgent.SCANNER,
            thought_type=ThoughtType.DECISION,
            content=f"\n\n{status}. Confidence: {confidence:.0%}",
            is_final=True,
            metadata={
                "scan_result": {
                    "launch_detected": launch_detected,
                    "confidence": confidence,
                    "signals_analyzed": len(signals),
                    "sources": self._get_signal_sources(signals),
                    "analysis": full_response,
                }
            },
        )

    async def _analyze_image(
        self, image_data: bytes, image_type: str, competitor_name: str, signals: list[LaunchSignal] | None = None
    ) -> AsyncGenerator[LaunchMessage]:
        """
        Analyze product screenshot/image for launch signals, together with `signals` when there are any.

        Uses Gemini's multimodal capabilities for image understanding.
        """
        yield LaunchMessage(
            agent=LaunchAgent.SCANNER,
            thought_type=ThoughtType.OBSERVATION,
            content=f"📸 Analyzing product image for {competitor_name}...",
        )

        posts = ""
        if signals:
            posts = f"""
RECENT SIGNALS ABOUT THEM ({len(signals)}):
{as_data(self._prepare_signal_summary(signals))}
Say whether these signals support what the image shows, and whether they point to a launch the image does not show.
"""

        image_prompt = f"""You are analyzing a product image/screenshot for competitive intelligence.

COMPETITOR: {competitor_name}
{posts}
Analyze this image thoroughly:

1. OBSERVATION: What product or announcement do you see?
   - Product name (if visible)
   - Visual design and branding
   - Key features highlighted
   - Pricing (if shown)
   - Release date (if shown)

2. ANALYSIS: Is this a NEW product or existing?
   - What visual cues indicate newness? ("New", "Introducing", launch graphics)
   - Product version numbers
   - "Coming soon" or availability indicators

3. ANALYSIS: Extract all visible product details:
   - Product specifications
   - Target audience signals
   - Competitive positioning statements
   - Call-to-action text

4. HYPOTHESIS: What market segment is this targeting?

5. DECISION: Is this evidence of a new product launch?
   - Confidence level (0-100%)
   - Launch type (new product, update, rebrand)

Be thorough - extract every piece of text and visual information relevant to competitive analysis.

{_SCANNER_VERDICT}"""

        full_response, failed = "", False
        async for chunk in ai_clients.analyze_image_stream(image_data, image_type, image_prompt, model=self.model):
            if chunk.is_final:
                failed = bool(chunk.text)
            elif chunk.text:
                full_response += chunk.text
                yield LaunchMessage(
                    agent=LaunchAgent.SCANNER,
                    thought_type=chunk.thought_type or ThoughtType.OBSERVATION,
                    content=chunk.text,
                )

        if failed or not full_response.strip():
            yield self._no_answer(LaunchAgent.SCANNER)
            return

        # The model's verdict; without one, the launch indicators in its analysis
        verdict = self._scanner_verdict(full_response)
        if verdict is None:
            launch_detected = any(
                kw in full_response.lower()
                for kw in ["new product", "launch", "introducing", "announcing", "just released", "now available"]
            )
            confidence = 0.8 if launch_detected else 0.2
        else:
            launch_detected, confidence = verdict

        status = "🚨 LAUNCH DETECTED IN IMAGE" if launch_detected else "✅ No launch indicators in image"
        if signals:
            status = "🚨 LAUNCH SIGNALS DETECTED" if launch_detected else "✅ No launch indicators"

        yield LaunchMessage(
            agent=LaunchAgent.SCANNER,
            thought_type=ThoughtType.DECISION,
            content=f"\n\n{status}. Confidence: {confidence:.0%}",
            is_final=True,
            metadata={
                "scan_result": {
                    "launch_detected": launch_detected,
                    "confidence": confidence,
                    "analysis_type": "image",
                    "analysis": full_response,
                }
            },
        )

    # =========================================================================
    # VALIDATOR AGENT - Confirm launch and extract details
    # =========================================================================

    async def run_validator_agent(
        self, scan_result: dict, competitor_name: str, signals: list[LaunchSignal]
    ) -> AsyncGenerator[LaunchMessage]:
        """
        Validator Agent: Confirms launch and extracts detailed product information.
        """
        yield LaunchMessage(
            agent=LaunchAgent.VALIDATOR,
            thought_type=ThoughtType.OBSERVATION,
            content="🔎 Validator Agent activated. Confirming launch details...",
        )

        # Get most relevant signal content for validation
        signal_details = self._get_detailed_signals(signals, limit=5)

        validator_prompt = f"""You are a competitive intelligence validator confirming a potential product launch.

COMPETITOR: {competitor_name}
INITIAL SCAN CONFIDENCE: {scan_result.get("confidence", 0):.0%}

SCANNER ANALYSIS:
{as_data(scan_result.get("analysis", "No analysis available"))}

DETAILED SIGNAL CONTENT:
{as_data(signal_details)}

Your task is to validate and extract launch details:

1. OBSERVATION: Review the scanner's findings. What evidence is strongest?

2. ANALYSIS: Determine launch type:
   - Is this a genuinely NEW product (never existed before)?
   - Is this a MAJOR UPDATE to existing product?
   - Is this a REBRAND or repositioning?
   - Is this MARKET EXPANSION (existing product, new region)?

3. ANALYSIS: Extract confirmed details:
   - Product name (exact, if mentioned)
   - Key features (list specific capabilities)
   - Target market/audience
   - Pricing (if any indication)
   - Launch date or availability

4. ANALYSIS: Assess information quality:
   - Is this from official sources or rumors?
   - How many independent sources confirm this?
   - Any contradictory information?

5. HYPOTHESIS: What competitive advantage is this product claiming?

6. DECISION: Final validation verdict with confidence adjustment.

End with a structured JSON block:
```json
{{
  "is_confirmed_launch": true/false,
  "launch_type": "new_product/major_update/rebrand/expansion/unknown",
  "confidence": 0-100,
  "product_name": "extracted name or 'Unknown'",
  "key_features": ["feature1", "feature2", "feature3"],
  "target_market": "description of target audience",
  "estimated_price": "price or price range if mentioned, else null",
  "launch_date": "date if mentioned, else 'TBD'",
  "official_source": true/false,
  "source_quality": "high/medium/low"
}}
```
"confidence" is how likely it is, from 0 to 100, that this is a real launch by {competitor_name}."""

        full_response, failed = "", False
        async for chunk in ai_clients.stream_gemini3(validator_prompt, model=self.model):
            if chunk.is_final:
                failed = bool(chunk.text)
            elif chunk.text:
                full_response += chunk.text
                yield LaunchMessage(
                    agent=LaunchAgent.VALIDATOR,
                    thought_type=chunk.thought_type or ThoughtType.ANALYSIS,
                    content=chunk.text,
                )

        if failed or not full_response.strip():
            yield self._no_answer(LaunchAgent.VALIDATOR)
            return

        # Parse validation results
        validated = self._parse_validator_json(full_response)

        confidence = _percent(validated.get("confidence"))
        product_name = validated.get("product_name", "Unknown Product")

        yield LaunchMessage(
            agent=LaunchAgent.VALIDATOR,
            thought_type=ThoughtType.DECISION,
            content=f"\n\n✅ Validation complete. Product: {product_name} | Confidence: {confidence:.0f}%",
            is_final=True,
            metadata={"validated": validated, "full_analysis": full_response},
        )

    # =========================================================================
    # ASSESSOR AGENT - Assess threat and recommend response
    # =========================================================================

    async def run_assessor_agent(
        self, scan_result: dict, validated: dict, competitor_name: str, your_product: str
    ) -> AsyncGenerator[LaunchMessage]:
        """
        Assessor Agent: Evaluates competitive threat and recommends response strategy.
        """
        yield LaunchMessage(
            agent=LaunchAgent.ASSESSOR,
            thought_type=ThoughtType.OBSERVATION,
            content="🎯 Assessor Agent activated. Evaluating competitive threat...",
        )

        confirmed = validated.get("is_confirmed_launch") is True
        key_features = validated.get("key_features") or ["Unknown"]
        if not isinstance(key_features, list):
            key_features = [key_features]
        launch_details = f"""- Product: {validated.get("product_name", "Unknown")}
- Launch Type: {validated.get("launch_type", "unknown")}
- Confirmed: {"yes" if confirmed else "no, it may be a rumour"}
- Confidence: {_percent(validated.get("confidence")):.0f}%
- Key Features: {", ".join(str(feature) for feature in key_features)}
- Target Market: {validated.get("target_market", "Unknown")}
- Price: {validated.get("estimated_price", "Unknown")}
- Launch Date: {validated.get("launch_date", "TBD")}"""

        assessor_prompt = f"""You are a competitive strategy assessor evaluating a competitor's product launch.

COMPETITOR: {competitor_name}
YOUR PRODUCT: {your_product}

VALIDATED LAUNCH DETAILS:
{as_data(launch_details)}

Your task is to assess the competitive threat:

1. OBSERVATION: How does this launch relate to your product space?

2. ANALYSIS: Direct Competition Assessment
   - Feature overlap with {your_product}
   - Price positioning comparison
   - Target audience overlap
   - Unique advantages of competitor's product

3. ANALYSIS: Market Impact Prediction
   - Which customer segments are most at risk?
   - Potential market share impact
   - Timeline of impact (immediate vs gradual)

4. HYPOTHESIS: How might customers react?
   - Likely switching behavior
   - Comparison shopping increase
   - Perception changes

5. RECOMMENDATION: Immediate Actions (within 24-48 hours)
   - Communication adjustments
   - Sales team briefing needs
   - Monitoring to set up

6. RECOMMENDATION: Strategic Response (within 1-4 weeks)
   - Product positioning adjustments
   - Pricing considerations
   - Feature roadmap implications
   - Marketing response options

7. RECOMMENDATION: Long-term Considerations
   - Product development priorities
   - Partnership opportunities
   - Market differentiation strategies

Rate overall threat level based on:
- CRITICAL: Direct competitor to your core product, strong features, aggressive pricing
- HIGH: Significant feature overlap, targets your key segments
- MEDIUM: Some overlap, different positioning or target market
- LOW: Minimal overlap, different market segment
- NONE: No competitive threat identified

End with a structured JSON block:
```json
{{
  "threat_level": "none/low/medium/high/critical",
  "threat_score": 0-100,
  "urgency": "immediate/soon/monitor/none",
  "impact_areas": ["area1", "area2"],
  "at_risk_segments": ["segment1", "segment2"],
  "immediate_actions": ["action1", "action2", "action3"],
  "strategic_actions": ["action1", "action2"],
  "monitoring_priorities": ["what to watch1", "what to watch2"],
  "competitive_advantages_to_emphasize": ["your advantage1", "your advantage2"],
  "estimated_response_budget": "low/medium/high",
  "recommended_timeline": "description of response timeline"
}}
```"""

        full_response, failed = "", False
        async for chunk in ai_clients.stream_gemini3(assessor_prompt, model=self.model):
            if chunk.is_final:
                failed = bool(chunk.text)
            elif chunk.text:
                full_response += chunk.text
                yield LaunchMessage(
                    agent=LaunchAgent.ASSESSOR,
                    thought_type=chunk.thought_type or ThoughtType.ANALYSIS,
                    content=chunk.text,
                )

        if failed or not full_response.strip():
            yield self._no_answer(LaunchAgent.ASSESSOR)
            return

        # Parse assessment results. The threat level is the model's, or there is none.
        assessment = self._parse_assessor_json(full_response)
        assessment["threat_level"] = self._threat_level(full_response)
        urgency = str(assessment.get("urgency") or "monitor")
        content = "\n\n⚠️ Assessment complete, but it gives no threat level."
        if assessment["threat_level"]:
            content = (
                f"\n\n✅ Assessment complete. Threat Level: {assessment['threat_level'].upper()}"
                f" | Urgency: {urgency.upper()}"
            )

        yield LaunchMessage(
            agent=LaunchAgent.ASSESSOR,
            thought_type=ThoughtType.RECOMMENDATION,
            content=content,
            is_final=True,
            metadata={"assessment": assessment, "launch_confirmed": confirmed, "full_analysis": full_response},
        )

    # =========================================================================
    # HELPER METHODS
    # =========================================================================

    @staticmethod
    def _no_answer(agent: LaunchAgent) -> LaunchMessage:
        """
        What an agent says when the model gave no answer, or its answer broke off (BUG-1092). A failed
        call read like an answer without a sign of a launch: "No product launch detected".
        """
        if agent == LaunchAgent.SCANNER:
            content = (
                "⚠️ The analysis could not be made: the AI did not answer. "
                "That does not mean that nothing was launched. Please try again later."
            )
        elif agent == LaunchAgent.VALIDATOR:
            content = (
                "⚠️ The launch could not be checked: the AI did not answer. "
                "The signals above still point to a launch. Please try again later."
            )
        else:
            content = (
                "⚠️ The threat of this launch could not be assessed: the AI did not answer. "
                "What was found about the launch is above. Please try again later."
            )
        return LaunchMessage(
            agent=agent,
            thought_type=ThoughtType.DECISION,
            content=f"\n\n{content}",
            is_final=True,
            metadata={"error": "no_answer"},
        )

    def _prepare_signal_summary(self, signals: list[LaunchSignal]) -> str:
        """Prepare signals as formatted text for Gemini."""
        if not signals:
            return "No signals available"

        lines = []
        for i, sig in enumerate(signals[:20], 1):  # Limit to 20 signals
            timestamp = sig.timestamp.strftime("%Y-%m-%d %H:%M") if sig.timestamp else "Unknown time"
            engagement = f" | Engagement: {sig.engagement}" if sig.engagement > 0 else ""
            author = f" | @{sig.author}" if sig.author else ""

            lines.append(f"[Signal {i}] [{sig.source.upper()}] {timestamp}{author}{engagement}")
            lines.append(f"Content: {sig.content[:300]}{'...' if len(sig.content) > 300 else ''}")
            if sig.url:
                lines.append(f"URL: {sig.url}")
            lines.append("")

        return "\n".join(lines)

    def _get_detailed_signals(self, signals: list[LaunchSignal], limit: int = 5) -> str:
        """Get detailed content from top signals for validation."""
        # Sort by engagement if available
        sorted_signals = sorted(signals, key=lambda x: x.engagement, reverse=True)

        lines = []
        for sig in sorted_signals[:limit]:
            lines.append(f"=== [{sig.source.upper()}] ===")
            lines.append(sig.content)
            lines.append("")

        return "\n".join(lines) if lines else "No detailed signals available"

    def _get_signal_sources(self, signals: list[LaunchSignal]) -> list[str]:
        """Get unique sources from signals."""
        return list(set(sig.source for sig in signals))

    def _scanner_verdict(self, response: str) -> tuple[bool, float] | None:
        """
        Whether a launch was detected, and how likely it is (0.0-1.0), as the JSON block at the
        end of the scanner's answer says; None without such a block. Less likely than
        min_confidence is not detected.
        """
        block = _json_block(response)
        if block is None or not isinstance(block.get("launch_detected"), bool) or "confidence" not in block:
            return None
        confidence = _percent(block["confidence"]) / 100
        return block["launch_detected"] and confidence >= self.min_confidence, confidence

    @staticmethod
    def _threat_level(response: str) -> str | None:
        """The threat level in the assessor's JSON block, or None when it names none of ThreatLevel's."""
        level = (_json_block(response) or {}).get("threat_level")
        level = level.strip().lower() if isinstance(level, str) else ""
        return level if level in set(ThreatLevel) else None

    def _analyze_scanner_response(self, response: str, signals: list[LaunchSignal]) -> tuple[bool, float]:
        """The scanner's own verdict; without one, the launch words in its answer and in the signals."""
        verdict = self._scanner_verdict(response)
        if verdict is not None:
            return verdict

        response_lower = response.lower()

        # Count keyword matches
        keyword_matches = sum(1 for kw in self.launch_keywords if kw in response_lower)

        # Check signal content for launch keywords
        signal_matches = sum(1 for sig in signals if any(kw in sig.content.lower() for kw in self.launch_keywords))

        # Calculate confidence
        base_confidence = 0.0

        if keyword_matches >= 3:
            base_confidence += 0.4
        elif keyword_matches >= 1:
            base_confidence += 0.2

        if signal_matches >= 2:
            base_confidence += 0.4
        elif signal_matches >= 1:
            base_confidence += 0.2

        # Boost for strong indicators
        strong_indicators = ["announcing", "introducing", "launching today", "now available"]
        if any(ind in response_lower for ind in strong_indicators):
            base_confidence += 0.2

        confidence = min(base_confidence, 1.0)
        launch_detected = confidence >= self.min_confidence

        return launch_detected, confidence

    def _parse_validator_json(self, response: str) -> dict:
        """Parse the JSON validation result."""
        default = {
            "is_confirmed_launch": False,
            "launch_type": "unknown",
            "confidence": 0,
            "product_name": "Unknown",
            "key_features": [],
            "target_market": "Unknown",
            "estimated_price": None,
            "launch_date": "TBD",
        }

        parsed = _json_block(response)
        if parsed is None:
            logger.warning("Launch validator: its answer has no JSON block that can be read")
        return {**default, **(parsed or {})}

    def _parse_assessor_json(self, response: str) -> dict:
        """Parse the JSON assessment result."""
        default = {
            "threat_level": "medium",
            "threat_score": 50,
            "urgency": "monitor",
            "impact_areas": [],
            "at_risk_segments": [],
            "immediate_actions": [],
            "strategic_actions": [],
            "monitoring_priorities": [],
        }

        parsed = _json_block(response)
        if parsed is None:
            logger.warning("Launch assessor: its answer has no JSON block that can be read")
        return {**default, **(parsed or {})}

    # =========================================================================
    # FULL ORCHESTRATION
    # =========================================================================

    async def analyze(
        self,
        signals: list[LaunchSignal],
        competitor_name: str,
        your_product: str,
        image_data: bytes | None = None,
        image_type: str = "png",
    ) -> AsyncGenerator[LaunchMessage]:
        """
        Run the full launch detection pipeline.

        Args:
            signals: List of social/news signals to analyze
            competitor_name: Name of competitor being monitored
            your_product: Name of your product (for threat assessment)
            image_data: Optional product screenshot for multimodal analysis
            image_type: Image MIME subtype (png, jpeg, etc.)

        Yields:
            LaunchMessage objects from each agent in sequence
        """
        if len(signals) < self.min_signals and not image_data:
            yield LaunchMessage(
                agent=LaunchAgent.SCANNER,
                thought_type=ThoughtType.DECISION,
                content="⚠️ Insufficient data: there is no post and no screenshot to analyse. "
                "That does not mean that nothing was launched.",
                is_final=True,
                metadata={"error": "insufficient_data"},
            )
            return

        # Phase 1: Scanner Agent. Without a result the model gave no answer, and the agent has said so
        scan_result = {}
        async for msg in self.run_scanner_agent(signals, competitor_name, image_data, image_type):
            yield msg
            if msg.is_final and msg.metadata.get("scan_result"):
                scan_result = msg.metadata["scan_result"]
        if not scan_result:
            return

        # If no launch detected, stop here (early exit)
        if not scan_result.get("launch_detected", False):
            yield LaunchMessage(
                agent=LaunchAgent.SCANNER,
                thought_type=ThoughtType.DECISION,
                content="✅ No product launch detected. Monitoring complete.",
                is_final=True,
                metadata={"status": "no_launch", "scan_result": scan_result},
            )
            return

        # Phase 2: Validator Agent
        validated = {}
        async for msg in self.run_validator_agent(scan_result, competitor_name, signals):
            yield msg
            if msg.is_final and msg.metadata.get("validated"):
                validated = msg.metadata["validated"]
        if not validated:
            return

        if validated.get("is_confirmed_launch") is not True:
            if _percent(validated.get("confidence")) < self.min_likelihood:
                yield LaunchMessage(
                    agent=LaunchAgent.VALIDATOR,
                    thought_type=ThoughtType.DECISION,
                    content="The launch could not be confirmed, so there is no threat to assess.",
                    is_final=True,
                    metadata={"status": "not_confirmed"},
                )
                return
            # It may be one: the assessment says what it would mean
            yield LaunchMessage(
                agent=LaunchAgent.VALIDATOR,
                thought_type=ThoughtType.DECISION,
                content="⚠️ The launch is not confirmed. The assessment says what it would mean if it is real.",
                is_final=False,
            )

        # Phase 3: Assessor Agent
        async for msg in self.run_assessor_agent(scan_result, validated, competitor_name, your_product):
            yield msg


# Singleton instance
launch_detector = LaunchDetector()
