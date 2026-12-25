"""Bounded display-only window alignment for external channels without stable message IDs.

Safety invariants:
1. Exact verbatim overlap is always tried first.
2. Bounded OCR display tolerance requires >= 3 consecutive ordered messages with
   >= 2 reliable substantial text anchors (length >= 12 alnum chars, non-ACK).
3. Whitespace between digits, ASCII alphanumerics, or Chinese numerals is NEVER
   collapsed ('1 0' != '10', 'I R' != 'IR', '二 十' != '二十').
4. Quantities, dates, amounts, models, units, negations, punctuation, and sender
   identities are strictly preserved; raw messages always pass unmodified to
   downstream business analysis.
5. Unalignable windows fail closed with 'window_gap' instead of silently skipping.
"""
from __future__ import annotations

from copy import deepcopy
import re
from typing import Any


MIN_OVERLAP_MESSAGES = 3
MIN_STRONG_ANCHORS = 2
MIN_STRONG_ALNUM_CHARS = 12

# Only decorative hand gestures; status/check/cross/keycap symbols are excluded.
HAND_CHARS = "👊✊🤜🤛💪🙏🤞👌👍👏🤝✋👋"
MODIFIER_CHARS = "\ufe0e\ufe0f\U0001f3fb\U0001f3fc\U0001f3fd\U0001f3fe\U0001f3ff"
HAND_SEQUENCE = rf"(?:[{HAND_CHARS}][{MODIFIER_CHARS}]*)+"
CHINESE_NUMERALS = frozenset("零〇一二三四五六七八九十百千万亿两壹贰叁肆伍陆柒捌玖拾佰仟萬億")
PLAIN_ACKS = frozenset({"好的", "收到", "好", "明白", "了解", "嗯", "ok", "OK"})
ACK_RE = re.compile(rf"^({'|'.join(sorted(PLAIN_ACKS, key=len, reverse=True))})\s*({HAND_SEQUENCE})?$")

COMPARE_FIELDS = (
    "type",
    "sender",
    "text",
    "quote",
    "shared_history",
    "sender_unknown",
    "label",
    "unrecognized",
    "uncertain",
    "uncertain_parts",
)
FIELD_DEFAULTS: dict[str, Any] = {
    "sender": "",
    "text": "",
    "quote": "",
    "shared_history": False,
    "sender_unknown": False,
    "label": "",
    "unrecognized": False,
    "uncertain": False,
    "uncertain_parts": [],
}


def _is_protected_token_char(char: str) -> bool:
    """Protect token boundaries between digits, ASCII alphanumerics, and Chinese numerals."""
    return bool(char) and (char.isdigit() or char in CHINESE_NUMERALS or (char.isascii() and char.isalnum()))


def normalize_boundary_whitespace(value: Any) -> Any:
    """Strip OCR layout whitespace only across CJK/symbol boundaries; never inside numbers or tokens."""
    if not isinstance(value, str):
        return value

    def _replace(match: re.Match[str]) -> str:
        left = value[match.start() - 1] if match.start() > 0 else ""
        right = value[match.end()] if match.end() < len(value) else ""
        return " " if _is_protected_token_char(left) and _is_protected_token_char(right) else ""

    return re.sub(r"\s+", _replace, value).strip()


class BoundedWindowAligner:
    """Align consecutive bounded chat snapshots with fail-closed OCR display tolerance."""

    def __init__(self, *, known_contact_stems: tuple[str, ...] = ()) -> None:
        self.known_contact_stems = tuple(s.strip() for s in known_contact_stems if s and s.strip())
        self._sender_patterns = [
            (stem, re.compile(rf"^{re.escape(stem)}\s*{HAND_SEQUENCE}$"))
            for stem in self.known_contact_stems
        ]

    def _canonical_sender(self, value: Any) -> Any:
        if not isinstance(value, str):
            return value
        stripped = value.strip()
        for stem, pattern in self._sender_patterns:
            if stripped == stem or pattern.fullmatch(stripped):
                return f"{stem}<decorative-hand>"
        return stripped

    def _canonical_text(self, value: Any) -> Any:
        normalized = normalize_boundary_whitespace(value)
        if not isinstance(normalized, str):
            return normalized
        ack_match = ACK_RE.fullmatch(normalized)
        return ack_match.group(1) if ack_match else normalized

    def canonical(self, message: dict[str, Any]) -> dict[str, Any]:
        result = {k: deepcopy(message.get(k, FIELD_DEFAULTS.get(k))) for k in COMPARE_FIELDS}
        if message.get("type") == "text":
            result["sender"] = self._canonical_sender(result["sender"])
            result["text"] = self._canonical_text(result["text"])
            result["quote"] = normalize_boundary_whitespace(result["quote"])
        return result

    def is_reliable(self, message: dict[str, Any]) -> bool:
        return (
            message.get("type") == "text"
            and not message.get("shared_history", False)
            and not message.get("sender_unknown", False)
            and not message.get("unrecognized", False)
            and not message.get("uncertain", False)
            and not message.get("uncertain_parts")
        )

    def is_strong_anchor(self, message: dict[str, Any]) -> bool:
        if not self.is_reliable(message):
            return False
        text = self._canonical_text(message.get("text", ""))
        if not isinstance(text, str) or text in PLAIN_ACKS:
            return False
        return sum(ch.isalnum() for ch in text) >= MIN_STRONG_ALNUM_CHARS

    def _exact_view(self, message: dict[str, Any]) -> dict[str, Any]:
        return {k: deepcopy(message.get(k, FIELD_DEFAULTS.get(k))) for k in COMPARE_FIELDS}

    def align(
        self,
        previous_window: list[dict[str, Any]],
        current_window: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Compute newly arrived messages by aligning previous_window suffix with current_window prefix.

        Returns a structured alignment receipt. Never modifies original message dicts.
        """
        prev_clean = [m for m in previous_window if m.get("type") != "time"]
        curr_clean = [m for m in current_window if m.get("type") != "time"]

        if not prev_clean:
            return {
                "aligned": True,
                "mode": "bootstrap",
                "overlap_count": 0,
                "strong_anchor_count": 0,
                "new_messages": deepcopy(curr_clean),
                "differences": [],
            }
        if not curr_clean:
            return {
                "aligned": False,
                "mode": "window_gap",
                "reason": "empty_current_window",
                "new_messages": [],
                "differences": [],
            }

        # 1. Try exact verbatim suffix/prefix match first (longest overlap first).
        max_len = min(len(prev_clean), len(curr_clean))
        for k in range(max_len, 0, -1):
            prev_slice = prev_clean[-k:]
            curr_slice = curr_clean[:k]
            if all(self._exact_view(a) == self._exact_view(b) for a, b in zip(prev_slice, curr_slice)):
                strong_count = sum(1 for m in curr_slice if self.is_strong_anchor(m))
                # Short exact overlap (< MIN_OVERLAP_MESSAGES) is accepted only when entire previous window fits.
                if k >= MIN_OVERLAP_MESSAGES or k == len(prev_clean):
                    return {
                        "aligned": True,
                        "mode": "exact",
                        "overlap_count": k,
                        "strong_anchor_count": strong_count,
                        "new_messages": deepcopy(curr_clean[k:]),
                        "differences": [],
                    }

        # 2. Try strictly bounded display-only OCR tolerance (requires >= 3 msgs and >= 2 strong anchors).
        for k in range(max_len, MIN_OVERLAP_MESSAGES - 1, -1):
            prev_slice = prev_clean[-k:]
            curr_slice = curr_clean[:k]
            if not all(self.is_reliable(a) and self.is_reliable(b) for a, b in zip(prev_slice, curr_slice)):
                continue
            if all(self.canonical(a) == self.canonical(b) for a, b in zip(prev_slice, curr_slice)):
                strong_count = sum(1 for m in curr_slice if self.is_strong_anchor(m))
                if strong_count < MIN_STRONG_ANCHORS:
                    continue
                diffs = []
                for idx, (old_m, new_m) in enumerate(zip(prev_slice, curr_slice)):
                    if self._exact_view(old_m) != self._exact_view(new_m):
                        diffs.append({"overlap_offset": idx, "before": deepcopy(old_m), "after": deepcopy(new_m)})
                return {
                    "aligned": True,
                    "mode": "bounded_ocr_display",
                    "overlap_count": k,
                    "strong_anchor_count": strong_count,
                    "new_messages": deepcopy(curr_clean[k:]),
                    "differences": diffs,
                }

        # 3. Fail closed: never guess or skip unaligned messages.
        return {
            "aligned": False,
            "mode": "window_gap",
            "reason": "no_reliable_overlap_found",
            "new_messages": [],
            "differences": [],
        }
