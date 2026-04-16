# services/response_sanitizer.py
"""
Centralized response sanitizer  validates AI-generated drafts before sending.

Used by BOTH the Email Agent (manual send) and Freshdesk Agent (auto-send).

Checks:
  1. Competitor brand mentions
  2. Non-TDO URLs (hallucinated or competitor)
  3. Banned/hollow phrases
  4. First-person "I" overuse (should be "we")
  5. Leaked internal prompt markers
  6. Minimum length / empty draft
  7. Missing brand sign-off
  8. Product URL validation (basic format check)

Config-driven: thresholds loaded from Config (no hardcoded magic numbers).
"""

import re
import logging
from typing import Optional
from config import Config

logger = logging.getLogger(__name__)


#  Loadable lists (from config or defaults) 
# These can be overridden via Config if needed; defaults are comprehensive.

COMPETITOR_BRANDS = getattr(Config, "SANITIZER_COMPETITOR_BRANDS", None) or [
    "amazon", "nordstrom", "macy's", "macys", "asos", "shein",
    "zara", "h&m", "fashion nova", "revolve", "lulus", "jjshouse",
    "azazie", "david's bridal", "davids bridal", "poshmark",
    "rent the runway", "bloomingdale", "neiman marcus", "saks",
]

BLOCKED_DOMAINS = getattr(Config, "SANITIZER_BLOCKED_DOMAINS", None) or [
    "amazon.com", "nordstrom.com", "macys.com", "asos.com",
    "shein.com", "zara.com", "revolve.com", "lulus.com",
    "jjshouse.com", "azazie.com", "poshmark.com",
]

ALLOWED_DOMAINS = getattr(Config, "SANITIZER_ALLOWED_DOMAINS", None) or [
    "thedressoutlet.com",
    "shop.app",
]

BANNED_PHRASES = getattr(Config, "SANITIZER_BANNED_PHRASES", None) or [
    "contact support",
    "contact our support",
    "reach out to support",
    "I understand your frustration",
    "I wish I could help",
    "as an AI",
    "as a language model",
    "I'm an AI",
    "I am an AI",
    "I cannot access",
    "I don't have access",
]

# Internal prompt markers that should NEVER appear in customer-facing text
INTERNAL_MARKERS = getattr(Config, "SANITIZER_INTERNAL_MARKERS", None) or [
    "EMAIL MISMATCH",
    "ELIGIBILITY VERDICT",
    "DESIGNER RECOMMENDATIONS",
    "OUT OF STOCK ALTERNATIVES",
    "SHIPSTATION",
    "ShipStation",
    "SECURITY RULE",
    "CLASSIFICATION RULES",
    "URGENCY GUIDE",
    "AGENT_PERSONA",
    "customer_message",       # leaked XML tags
    "</customer_message>",
    "SIMILAR PRODUCTS FROM THE DRESS OUTLET",
    "[LIVE ",
    "[from local records]",
]

# UI artifact patterns that should never appear in customer-facing drafts
# These are dashboard button labels or editor elements that bleed into draft text
UI_ARTIFACT_PATTERNS = getattr(Config, "SANITIZER_UI_ARTIFACT_PATTERNS", None) or [
    r"✏️\s*Edit\s*Reply",
    r"\[Edit\s*Reply\]",
    r"Edit\s*Reply",
    r"Send\s*Reply",
    r"Regenerate\s*Draft",
    r"\[Draft\]",
    r"\[Pending\s*Review\]",
]

import re as _re_module
_COMPILED_UI_PATTERNS = [_re_module.compile(p, _re_module.IGNORECASE) for p in UI_ARTIFACT_PATTERNS]

# Config-driven thresholds
MIN_DRAFT_LENGTH = getattr(Config, "SANITIZER_MIN_DRAFT_LENGTH", 50)
MAX_I_COUNT      = getattr(Config, "SANITIZER_MAX_I_COUNT", 2)


#  Warning levels 
# "BLOCKED:" prefix = hard block  cannot auto-send
# Everything else   = soft warning  log but allow send

def sanitize_reply(
    draft: str,
    ticket_id: int | str = None,
    context: str = "",
) -> tuple[str, list[str]]:
    """
    Validate and clean an AI-generated draft before sending.

    Args:
        draft:     The AI-generated reply text
        ticket_id: For logging (ticket or email ID)
        context:   "email" or "freshdesk"  for agent-specific rules (future)

    Returns:
        (cleaned_draft: str, warnings: list[str])

    If any warning starts with "BLOCKED:", the draft should NOT be auto-sent.
    """
    if not draft or not draft.strip():
        return "", ["BLOCKED: empty draft"]

    warnings: list[str] = []
    cleaned = draft

    draft_lower = draft.lower()
    
    #  0a. Subject line strip — Claude sometimes outputs "Subject: Re: ..." as first line
    subject_match = re.match(r'^Subject\s*:.+\n?', cleaned, re.IGNORECASE)
    if subject_match:
        cleaned = cleaned[subject_match.end():].strip()
        warnings.append("Stripped subject line from draft (should not appear in reply body)")

    #  0b. Salutation Guard (Email Address Check) 
    # Replaces "Dear [email]" or "Hi [email]" with "Dear Customer"
    email_salutation_pattern = r"(?i)\b(Dear|Hi|Hello|Greetings)\s+[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}"
    if re.search(email_salutation_pattern, cleaned):
        cleaned = re.sub(
            email_salutation_pattern,
            r"\1 Customer",
            cleaned
        )
        warnings.append("Cleaned email address from salutation.")

    #  1. Competitor brand mentions 
    for brand in COMPETITOR_BRANDS:
        if brand.lower() in draft_lower:
            warnings.append(f"BLOCKED: mentions competitor '{brand}'")

    #  2. Non-allowed URLs 
    urls = re.findall(r'https?://[^\s<>"\']+', draft)
    for url in urls:
        url_lower = url.lower()
        is_allowed = any(d in url_lower for d in ALLOWED_DOMAINS)
        if not is_allowed:
            # Check if it's a known blocked domain
            is_blocked = any(d in url_lower for d in BLOCKED_DOMAINS)
            if is_blocked:
                warnings.append(f"BLOCKED: contains competitor URL: {url}")
            else:
                warnings.append(f"Unrecognised URL (may be hallucinated): {url}")

    #  3. Banned phrases 
    for phrase in BANNED_PHRASES:
        if phrase.lower() in draft_lower:
            warnings.append(f"Contains banned phrase: '{phrase}'")
            # Remove the phrase from output
            cleaned = re.sub(
                re.escape(phrase), "", cleaned, flags=re.IGNORECASE
            ).strip()

    #  4. First-person "I" overuse 
    # Match standalone "I" but not inside words like "In" or proper nouns
    i_count = len(re.findall(r'(?<![A-Z])\bI\b(?!\s+[A-Z][a-z])', draft))
    if i_count > MAX_I_COUNT:
        warnings.append(
            f"Uses first person 'I' {i_count} times (should use 'we')"
        )

    #  5. Leaked internal markers 
    for marker in INTERNAL_MARKERS:
        if marker in draft:
            warnings.append(f"BLOCKED: leaks internal marker '{marker}'")
            # Remove the leaked marker
            cleaned = cleaned.replace(marker, "").strip()

    #  5b. UI artifact bleed (dashboard buttons / editor labels in draft) 
    for pattern in _COMPILED_UI_PATTERNS:
        if pattern.search(cleaned):
            warnings.append(f"BLOCKED: UI artifact detected in draft (pattern: {pattern.pattern!r})")
            cleaned = pattern.sub("", cleaned).strip()

    #  6. Minimum length 
    if len(cleaned.strip()) < MIN_DRAFT_LENGTH:
        warnings.append(
            f"Draft is suspiciously short ({len(cleaned.strip())} chars, "
            f"min={MIN_DRAFT_LENGTH})"
        )

    #  7. Missing brand sign-off 
    if "dress outlet" not in draft_lower:
        warnings.append("Missing brand sign-off ('Dress Outlet' not found)")

    #  8. Cleanup: collapse double-spaces from phrase removal 
    cleaned = re.sub(r"  +", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)

    if warnings:
        blocked = [w for w in warnings if w.startswith("BLOCKED:")]
        soft    = [w for w in warnings if not w.startswith("BLOCKED:")]
        logger.warning(
            f"[sanitizer] #{ticket_id}: "
            f"{len(blocked)} block(s), {len(soft)} warning(s) | "
            + "; ".join(warnings[:4])
        )

    return cleaned, warnings


def is_safe_to_send(warnings: list[str]) -> bool:
    """
    Return False if any warning is a BLOCKED-level issue.
    Used by agent_runner to decide: auto-send vs. downgrade to human review.
    """
    return not any(w.startswith("BLOCKED:") for w in warnings)


def draft_quality_score(draft: str, warnings: list[str], confidence: str = "medium") -> dict:
    """
    Return a lightweight quality signal for a draft reply.
    Used by the dashboard to surface low-quality drafts before human review.

    Returns:
        {
          "score":      "good" | "review" | "poor",
          "word_count": int,
          "blocked":    bool,
          "warnings":   int,   # count of non-blocking warnings
          "reason":     str,   # human-readable summary
        }
    """
    if not draft or not draft.strip():
        return {"score": "poor", "word_count": 0, "blocked": True, "warnings": 0, "reason": "Empty draft"}

    word_count = len(draft.split())
    blocked    = not is_safe_to_send(warnings)
    soft_count = sum(1 for w in warnings if not w.startswith("BLOCKED:"))

    if blocked:
        reason = next((w for w in warnings if w.startswith("BLOCKED:")), "Blocked")
        return {"score": "poor", "word_count": word_count, "blocked": True, "warnings": soft_count, "reason": reason}

    issues = []
    if word_count < 80:
        issues.append(f"too short ({word_count} words)")
    if word_count > 280:
        issues.append(f"too long ({word_count} words)")
    if confidence == "low":
        issues.append("low AI confidence")
    if soft_count > 2:
        issues.append(f"{soft_count} sanitizer warnings")

    if issues:
        return {"score": "review", "word_count": word_count, "blocked": False, "warnings": soft_count, "reason": "; ".join(issues)}

    return {"score": "good", "word_count": word_count, "blocked": False, "warnings": soft_count, "reason": "OK"}
