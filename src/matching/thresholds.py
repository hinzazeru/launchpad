"""The bar a match must clear to count as "high quality".

This existed as three disagreeing literals: the two web-search paths in
``backend/routers/search.py`` counted ``>= 0.85`` while the scheduled path in
``backend/services/webapp_scheduler.py`` counted ``>= 0.70``, and the Telegram
notification hardcoded "(70%+)" in its text.

The consequence was silent and worse than the duplication itself: a scheduled
run reporting "1 high quality" and the dashboard reporting "1 high match" were
measuring different things, so the two numbers were never comparable — and the
Telegram counts read optimistically against the UI the user checks them in.

0.85 is the unified value. Configurable via ``matching.high_match_threshold``
(or the ``MATCHING_HIGH_MATCH_THRESHOLD`` env var on Railway, where there is no
config.yaml).

With the matching rubric on (``matching.rubric.enabled``), scores are on the
rubric's scale and the bars come from ``matching.rubric.*`` instead: 0.80 to
alert and 65 for the weekly digest, both chosen from the user's ratings
(tasks/tasks-matching-rubric.md).
"""

import logging
from typing import Any, Callable, Iterable, Optional

logger = logging.getLogger(__name__)

DEFAULT_HIGH_MATCH_THRESHOLD = 0.85
RUBRIC_HIGH_MATCH_THRESHOLD = 0.80
DEFAULT_DIGEST_MIN_SCORE = 78.0
RUBRIC_DIGEST_MIN_SCORE = 65.0

_CONFIG_KEY = "matching.high_match_threshold"
_RUBRIC_KEY = "matching.rubric.high_match_threshold"


def rubric_enabled(config: Optional[Any] = None) -> bool:
    """Whether matching scores with the rubric (``matching.rubric.enabled``)."""
    if config is None:
        from src.config import get_config
        config = get_config()
    value = config.get("matching.rubric.enabled", False)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def get_high_match_threshold(config: Optional[Any] = None) -> float:
    """Return the configured high-match threshold as a 0.0-1.0 float.

    Falls back to :data:`DEFAULT_HIGH_MATCH_THRESHOLD` when unset, unparseable,
    or outside (0, 1]. A bad config value must not silently reclassify every
    match, so it is logged and ignored rather than honoured.
    """
    if config is None:
        from src.config import get_config
        config = get_config()

    if rubric_enabled(config):
        key, default = _RUBRIC_KEY, RUBRIC_HIGH_MATCH_THRESHOLD
    else:
        key, default = _CONFIG_KEY, DEFAULT_HIGH_MATCH_THRESHOLD
    raw = config.get(key, default)

    try:
        value = float(raw)
    except (TypeError, ValueError):
        logger.warning("%s=%r is not a number; using %s", key, raw, default)
        return default

    if not 0.0 < value <= 1.0:
        logger.warning("%s=%s is outside (0, 1]; using %s", key, value, default)
        return default

    return value


def get_digest_min_score(config: Optional[Any] = None) -> float:
    """The weekly digest's floor, 0-100: the band under the alert threshold."""
    if config is None:
        from src.config import get_config
        config = get_config()
    if rubric_enabled(config):
        key, default = "matching.rubric.digest_min_score", RUBRIC_DIGEST_MIN_SCORE
    else:
        key, default = "notifications.weekly_digest.min_score", DEFAULT_DIGEST_MIN_SCORE
    try:
        return float(config.get(key, default))
    except (TypeError, ValueError):
        logger.warning("%s is not a number; using %s", key, default)
        return default


def format_high_match_threshold(config: Optional[Any] = None) -> str:
    """The threshold as it appears in user-facing text, e.g. ``"85%"``."""
    return f"{round(get_high_match_threshold(config) * 100)}%"


def count_high_matches(
    matches: Iterable,
    score_fn: Callable[[Any], float],
    config: Optional[Any] = None,
) -> int:
    """Count matches whose score clears the high-match threshold."""
    threshold = get_high_match_threshold(config)
    return sum(1 for m in matches if score_fn(m) >= threshold)
