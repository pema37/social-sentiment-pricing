"""
Which merchants the Intelligence Environment may price for (BUG-319, review E4).

The IE orchestrator (services/scoring/ie_orchestrator.py) does not match the components it is
wired to: for every product it raises, and the rule's price is used (BUG-319). Until 2026-12-16
RecommendationService._try_ie_recommendation still ran it for every product of every merchant:
it built the orchestrator and its components, ran the scoring engine in a thread, discarded the
result when the orchestrator raised, and logged a WARNING, on every recommendation of the hourly
run.

IE_ENABLED_MERCHANTS holds the ids (str(user_id)) of the merchants for whom it runs. It is empty:
the IE is off for every merchant (decided 2026-12-16), and _try_ie_recommendation returns None at
once: no orchestrator is built, the modules create_ie_orchestrator() imports when it is called (the
bandit, the experiment manager, the strategies, the calibrator, the context injector) are not
imported for it, and no thread is started. The services.scoring package itself is still imported
once, with recommendation_service. Whether to wire the IE properly and switch it on merchant by
merchant (BUG-319's plan, step 2), or to archive it, is the owner's decision. Repairing the wiring
changes live recommended prices, so no merchant should be added here before that.

A module constant, not a database column: no table holds a per-merchant switch (PricingSettings
has no IE column, core/config.py is protected, Integration.settings is per store and replaced
wholesale by the merchant's own update), and no migration is part of this change.
"""

from typing import Any

# The merchants (str(user_id)) the Intelligence Environment may price for. Empty: nobody.
IE_ENABLED_MERCHANTS: frozenset[str] = frozenset()


def ie_enabled_for(merchant_id: Any) -> bool:
    """Whether the Intelligence Environment runs for the merchant (a user id, or its text)."""
    return str(merchant_id) in IE_ENABLED_MERCHANTS
