"""
Tests for the ActualPrice trust scoring pipeline.
Aligned with actual service signatures:
  - AuthorScorer.score_author(profile: AuthorProfile) → AuthorTrustScore
  - ContentAnalyzer.analyze(content_id, text) → ContentAnalysis (content_quality_score)
  - CampaignDetector.detect(mentions) → CampaignDetectionResult (is_campaign_detected)
  - TrustScoringService.score_author(profile, username, source)
  - TrustScoringService.analyze_content(content_id, text)
"""

import dataclasses
import random
from datetime import UTC, datetime, timedelta

import pytest


def _make_profile(**overrides):
    """Create an AuthorProfile using only fields the dataclass actually has."""
    from services.trust_scoring.schemas import AuthorProfile

    valid_fields = {f.name for f in dataclasses.fields(AuthorProfile)}

    # Map common test names to possible real field names
    aliases = {
        "karma": ["karma", "karma_score", "total_karma", "comment_karma"],
        "subreddit_diversity": ["subreddit_diversity", "community_diversity", "subreddit_count"],
        "post_count": ["post_count", "total_posts", "posts"],
        "verified_email": ["verified_email", "email_verified", "is_verified"],
        "account_age_days": ["account_age_days", "age_days"],
        "username": ["username", "author_id", "name"],
    }

    kwargs = {}
    for key, value in overrides.items():
        if key in valid_fields:
            kwargs[key] = value
        else:
            # Try aliases
            for alias in aliases.get(key, []):
                if alias in valid_fields:
                    kwargs[alias] = value
                    break

    # Fill required fields with sensible defaults if not provided
    for f in dataclasses.fields(AuthorProfile):
        if f.name not in kwargs and f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING:
            # Provide defaults based on type
            if f.type in ("str", str):
                kwargs[f.name] = "test_user"
            elif f.type in ("int", int):
                kwargs[f.name] = 100
            elif f.type in ("float", float):
                kwargs[f.name] = 0.5
            elif f.type in ("bool", bool):
                kwargs[f.name] = True

    return AuthorProfile(**kwargs)


class TestAuthorScorer:
    def test_profile_creates_successfully(self):
        """AuthorProfile should be constructable with _make_profile helper."""
        profile = _make_profile(username="test", account_age_days=500)
        assert profile is not None

    def test_established_author_scores_high(self):
        from services.trust_scoring.author_scorer import AuthorScorer

        scorer = AuthorScorer()
        profile = _make_profile(
            username="audiofan42",
            account_age_days=1200,
            karma=15000,
            post_count=300,
            subreddit_diversity=12,
        )
        result = scorer.score_author(profile)
        assert result.trust_score >= 0.5

    def test_new_account_scores_low(self):
        from services.trust_scoring.author_scorer import AuthorScorer

        scorer = AuthorScorer()
        profile = _make_profile(
            username="newuser_xyz123",
            account_age_days=2,
            karma=1,
            verified_email=False,
            post_count=1,
            subreddit_diversity=1,
        )
        result = scorer.score_author(profile)
        assert result.trust_score <= 0.6

    def test_score_always_bounded(self):
        from services.trust_scoring.author_scorer import AuthorScorer

        scorer = AuthorScorer()
        for kwargs in [
            dict(username="x", account_age_days=0),
            dict(username="x", account_age_days=100000),
        ]:
            profile = _make_profile(**kwargs)
            result = scorer.score_author(profile)
            assert 0.0 <= result.trust_score <= 1.0

    def test_result_has_expected_fields(self):
        from services.trust_scoring.author_scorer import AuthorScorer

        scorer = AuthorScorer()
        profile = _make_profile(username="test", account_age_days=100)
        result = scorer.score_author(profile)
        assert hasattr(result, "trust_score")
        assert hasattr(result, "trust_level")


class TestContentAnalyzer:
    def test_genuine_review_scores_high(self):
        from services.trust_scoring.content_analyzer import ContentAnalyzer

        analyzer = ContentAnalyzer()
        result = analyzer.analyze(
            "test-001",
            "I've been using these headphones for 3 months. The sound quality is "
            "excellent for the price range - clear highs and decent bass. Battery "
            "lasts about 18 hours. Only downside is ear cups get warm after 2 hours. 8/10.",
        )
        assert result.content_quality_score >= 0.4

    def test_spam_review_scores_low(self):
        from services.trust_scoring.content_analyzer import ContentAnalyzer

        analyzer = ContentAnalyzer()
        result = analyzer.analyze(
            "test-002",
            "BUY NOW!!! BEST DEAL EVER!!! CLICK HERE!!! AMAZING PRODUCT BUY BUY BUY!!!",
        )
        assert result.content_quality_score <= 0.5

    def test_empty_content_scores_low(self):
        from services.trust_scoring.content_analyzer import ContentAnalyzer

        analyzer = ContentAnalyzer()
        result = analyzer.analyze("test-003", "")
        assert result.content_quality_score <= 0.6

    def test_short_vs_detailed_content(self):
        from services.trust_scoring.content_analyzer import ContentAnalyzer

        analyzer = ContentAnalyzer()
        short = analyzer.analyze("t4", "Good.")
        detailed = analyzer.analyze(
            "t5",
            "After 3 months of daily use, the 40mm drivers still deliver clear audio. "
            "Battery lasts 18.5 hours. The 250g weight is comfortable for 2-hour sessions.",
        )
        assert detailed.content_quality_score >= short.content_quality_score

    def test_caps_text_penalized(self):
        from services.trust_scoring.content_analyzer import ContentAnalyzer

        analyzer = ContentAnalyzer()
        caps = analyzer.analyze("t6", "THIS IS THE BEST PRODUCT EVER MADE I LOVE IT SO MUCH")
        normal = analyzer.analyze("t7", "This is the best product ever made, I love it so much.")
        assert caps.content_quality_score <= normal.content_quality_score

    def test_url_heavy_penalized(self):
        from services.trust_scoring.content_analyzer import ContentAnalyzer

        analyzer = ContentAnalyzer()
        result = analyzer.analyze(
            "t8",
            "Check https://spam1.com https://spam2.com https://spam3.com https://spam4.com!!!",
        )
        assert result.content_quality_score <= 0.6

    def test_promotional_language_low(self):
        from services.trust_scoring.content_analyzer import ContentAnalyzer

        analyzer = ContentAnalyzer()
        result = analyzer.analyze(
            "t9",
            "USE CODE SAVE20 FOR 20% OFF! Limited time offer! Shop now at our store!",
        )
        assert result.content_quality_score <= 0.6

    def test_legitimate_negative_review_decent(self):
        from services.trust_scoring.content_analyzer import ContentAnalyzer

        analyzer = ContentAnalyzer()
        result = analyzer.analyze(
            "t10",
            "I'm disappointed with these headphones. After 2 weeks, the left ear cup "
            "stopped working. Bluetooth range is only 10 feet, not the advertised 30. "
            "Returning for a refund.",
        )
        assert result.content_quality_score >= 0.3

    def test_remembers_the_latest_contents_only(self):
        """It lives as long as the application, and kept the shingles of every text it ever saw (BUG-669)."""
        from services.trust_scoring.content_analyzer import ContentAnalyzer

        analyzer = ContentAnalyzer()
        analyzer._max_recent = 5
        texts = [f"post number {n} about the serum with its own words {n * 7}" for n in range(9)]
        for n, text in enumerate(texts):
            analyzer.analyze(f"c{n}", text)

        assert analyzer.get_stats() == {"hash_cache_size": 5, "fuzzy_cache_size": 5, "recent_content_size": 5}
        assert analyzer.analyze("copy of the last", texts[8]).is_duplicate is True
        assert analyzer.analyze("copy of the first", texts[0]).is_duplicate is False

    def test_a_text_that_keeps_coming_is_not_forgotten(self):
        """The latest contents: a copy counts as seen now, however long ago the first one was."""
        from services.trust_scoring.content_analyzer import ContentAnalyzer

        analyzer = ContentAnalyzer()
        analyzer._max_recent = 5
        analyzer.analyze("first", "buy this serum in my shop today")

        copies = []
        for n in range(4):
            for other in range(3):
                analyzer.analyze(f"c{n}-{other}", f"post number {n} {other} with its own words {n * 7 + other}")
            copies.append(analyzer.analyze(f"copy {n}", "buy this serum in my shop today").duplicate_count)

        assert copies == [2, 3, 4, 5]

    def test_nor_is_one_that_is_sent_again_under_its_own_id(self):
        from services.trust_scoring.content_analyzer import ContentAnalyzer

        analyzer = ContentAnalyzer()
        analyzer._max_recent = 5
        serum = "buy this serum in my shop today"
        for content_id, text in [
            ("first", serum),
            *((f"a{n}", f"post number {n} with its own words") for n in range(4)),
        ]:
            analyzer.analyze(content_id, text)

        analyzer.analyze("first", serum)
        for n in range(4):
            analyzer.analyze(f"b{n}", f"another post, number {n}, with other words")

        assert "first" in analyzer._fuzzy_cache
        assert analyzer.analyze("copy", serum).is_duplicate is True

    def test_a_huge_text_leaves_little_behind(self):
        from services.trust_scoring.content_analyzer import ContentAnalyzer

        analyzer = ContentAnalyzer()
        analyzer.analyze("c1", "a very long post " * 10_000)

        [(content_id, kept)] = analyzer._recent_content
        assert content_id == "c1"
        assert sum(map(len, kept)) <= 3000


class TestCampaignDetector:
    @staticmethod
    def _mentions(posts, minutes=lambda n: n * 60):
        """(author, text) of each post, an hour apart unless said otherwise."""
        from services.trust_scoring.campaign_detector import MentionData

        start = datetime(2026, 12, 1, tzinfo=UTC)
        return [
            MentionData(f"m{n}", author, text, published_at=start + timedelta(minutes=minutes(n)))
            for n, (author, text) in enumerate(posts)
        ]

    def test_copied_posts_of_different_authors(self):
        from services.trust_scoring.campaign_detector import CampaignDetector

        copied = "this serum changed my skin in two weeks and everybody asks me what I use for it now"
        posts = [
            ("anna", copied),
            ("anna", copied),  # her own copy counts with the others' posts, not with her own
            ("ben", copied + " honestly"),
            ("carl", copied),
            ("dora", "the bottle leaked and the shop sent me a new one after I wrote to them twice"),
            ("emil", "does anybody know whether this works together with retinol or should I alternate"),
        ]

        result = CampaignDetector().detect(self._mentions(posts))

        [signal] = [s for s in result.signals if s.signal_type == "content_similarity"]
        assert signal.evidence == {
            "similar_pairs": 5,
            "avg_similarity": round((2 + 3 * 16 / 17) / 5, 3),
            "unique_authors": 3,
            "suspicious_posts": 4,
        }
        assert signal.strength == pytest.approx((2 + 3 * 16 / 17) / 5 * 0.5)
        assert sorted(result.suspicious_content_ids) == ["m0", "m1", "m2", "m3"]

    def test_the_first_of_the_largest_bursts(self):
        """A burst is the half hour that begins with a post, its end included."""
        from services.trust_scoring.campaign_detector import CampaignDetector

        detector = CampaignDetector()
        detector.burst_threshold = 4
        chance = random.Random(3)
        for at in ([0, 10, 20, 30, 31, 40, 50, 60, 200, 210, 220, 230], [chance.randrange(300) for _ in range(150)]):
            posts = [(f"author{n}", f"post {n}") for n in range(len(at))]

            signal, authors = detector._detect_burst_activity(self._mentions(posts, minutes=at.__getitem__))

            count, first = max((sum(1 for t in at if first <= t <= first + 30), -first) for first in at)
            assert signal.evidence["burst_count"] == count
            assert authors == {f"author{n}" for n, t in enumerate(at) if -first <= t <= -first + 30}


class TestTrustScoringService:
    def test_service_initializes(self):
        from services.trust_scoring.service import TrustScoringService

        service = TrustScoringService()
        assert service is not None

    def test_has_score_author(self):
        from services.trust_scoring.service import TrustScoringService

        service = TrustScoringService()
        assert callable(getattr(service, "score_author", None))

    def test_has_analyze_content(self):
        from services.trust_scoring.service import TrustScoringService

        service = TrustScoringService()
        assert callable(getattr(service, "analyze_content", None))

    def test_has_detect_campaign(self):
        from services.trust_scoring.service import TrustScoringService

        service = TrustScoringService()
        assert callable(getattr(service, "detect_campaign", None))

    def test_score_author_returns_result(self):
        from services.trust_scoring.service import TrustScoringService

        service = TrustScoringService()
        profile = _make_profile(username="test_user", account_age_days=500)
        result = service.score_author(profile, "test_user", "reddit")
        assert result is not None
        assert 0.0 <= result.trust_score <= 1.0

    def test_analyze_content_returns_result(self):
        from services.trust_scoring.service import TrustScoringService

        service = TrustScoringService()
        result = service.analyze_content(
            "svc-001",
            "Great product, been using it for weeks.",
        )
        assert result is not None
        assert hasattr(result, "content_quality_score")
