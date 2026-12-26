"""Deterministic <1 ms verifiers & guards for local 4B computer-use reliability.

Clean-room implementations of:
- `EndCheck`: catches classic small-model premature-`done` and passive-`say`
  failure modes in <1 ms before accepting task completion (1 bounce budget).
- `SelectionGuard`: prevents `type` / `Return` / `Delete` from silently wiping
  selected user text, and escalates Close/Discard on non-empty multi-line drafts.
- `should_skip_image`: strict whitelist allowing unambiguous single-control
  turns to skip JPEG attachment for faster local 4B prefill without ever going
  blind on visual/spatial requests.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Iterable

from ..commands import Command, Spot

# ------------------------------------------------------------------ EndCheck
_COPY_TASK = re.compile(r"\b(?:copy|copied|clipboard)\b", re.I)
_SAVE_CLOSE_TASK = re.compile(r"\b(?:save|close|quit|exit)\b", re.I)
_SECOND_STEP = re.compile(
    r"\b(?:open|launch|go\s+to|visit)\b.+\b(?:and|then)\b\s+"
    r"(?:type|write|search|find|click|select|tell|read|check|fill|compose|send|play|scroll|copy|download)\b",
    re.I,
)
_PASSIVE_OFFER = re.compile(
    r"(?:"
    r"\b(?:would\s+you\s+like\s+me\s+to|do\s+you\s+want\s+me\s+to|shall\s+i|want\s+me\s+to)\b|"
    r"\b(?:let\s+me\s+know\s+if\s+you(?:'d|\s+would)?\s+like)\b|"
    r"\b(?:i\s+can\s+(?:click|open|type|press|scroll|do\s+that)\s+(?:for\s+you|now|if\s+you))|"
    r"\b(?:i(?:'ll|\s+will)\s+(?:click|open|type|press|go\s+ahead)\b)"
    r")",
    re.I,
)
_SAVE_DIALOG_SAVE = re.compile(r"^(?:save|save\s+changes|yes,?\s*save)$", re.I)
_SAVE_DIALOG_DISCARD = re.compile(r"^(?:don'?t\s+save|do\s+not\s+save|discard|discard\s+changes|close\s+without\s+saving)$", re.I)


@dataclass(frozen=True)
class EndCheckResult:
    ok: bool
    code: str = ""  # nothingCopied | nothingWritten | saveStillAsked | leftUnwritten | offered
    feedback: str = ""


def _save_dialog_open(spots: dict[int, Spot]) -> bool:
    names = [s.name.strip() for s in spots.values() if s.name]
    has_save = any(_SAVE_DIALOG_SAVE.match(n) for n in names)
    has_discard = any(_SAVE_DIALOG_DISCARD.match(n) for n in names)
    return has_save and has_discard


def check_turn_end(
    *,
    task: str,
    done_summary: str | None,
    said_texts: list[str],
    turn_cmds: list[Command],
    spots: dict[int, Spot],
    screen_changed: bool,
    copied_changed: bool | None = None,
    dry_run: bool = False,
) -> EndCheckResult:
    """Zero-LLM <1 ms termination check before accepting `done` or passive `say`."""
    verbs = [c.verb for c in turn_cmds]

    # 1. Passive offer / promise (`say "Would you like me to click..."`) without acting
    if done_summary is None and not any(v in {"click", "double", "drag", "type", "press", "open", "scroll"} for v in verbs):
        for s in said_texts:
            if _PASSIVE_OFFER.search(s):
                return EndCheckResult(
                    False,
                    "offered",
                    "The user already asked you to do this — act directly now instead of offering or promising to do it.",
                )
        return EndCheckResult(True)

    if done_summary is None:
        return EndCheckResult(True)

    # 2. `leftUnwritten` / `unseen`: opened an app/URL and immediately said `done` on a 2-step request
    if "open" in verbs and not any(v in {"click", "double", "type", "press"} for v in verbs):
        if _SECOND_STEP.search(task):
            return EndCheckResult(
                False,
                "leftUnwritten",
                "You only opened the target and finished before completing the second part of the request. "
                "Wait for it to appear on screen and finish the remaining step.",
            )

    if dry_run:
        return EndCheckResult(True)

    # 3. `nothingCopied`: task asked to copy, model pressed copy, clipboard unchanged
    if _COPY_TASK.search(task) and copied_changed is False:
        pressed_copy = any(
            c.verb == "press" and set(c.args.get("keys") or ()) in ({"control", "c"}, {"cmd", "c"})
            for c in turn_cmds
        )
        if pressed_copy:
            return EndCheckResult(
                False,
                "nothingCopied",
                "Clipboard did not change after pressing Copy. Select the target text (triple-click or Ctrl/Cmd+A) first, then copy again.",
            )

    # 4. `nothingWritten`: typed text and immediately called done, yet no field had focus and screen did not change
    if "type" in verbs and not screen_changed:
        any_focused_field = any(s.focused and s.is_field for s in spots.values())
        clicked_this_turn = any(v in {"click", "double"} for v in verbs)
        if spots and not any_focused_field and not clicked_this_turn:
            return EndCheckResult(
                False,
                "nothingWritten",
                "No text field had keyboard focus and the screen did not change after typing. Click the input field first, then type.",
            )

    # 5. `saveStillAsked`: task asked to save/close, yet a Save / Don't Save dialog is still open
    if _SAVE_CLOSE_TASK.search(task) and _save_dialog_open(spots):
        return EndCheckResult(
            False,
            "saveStillAsked",
            "A Save / Don't Save dialog is still open on screen. Choose Save (or Cancel if unsure) before saying done.",
        )

    return EndCheckResult(True)


# ------------------------------------------------------------ SelectionGuard
@dataclass(frozen=True)
class SelectionInfo:
    """Privacy-safe metadata about the focused control (never holds raw text)."""

    has_selection: bool = False
    selection_len: int = 0
    text_len: int = 0
    is_multiline: bool = False
    is_password: bool = False


_REPLACE_INTENT = re.compile(
    r"\b(?:replace|overwrite|clear|delete|remove|erase|cut|rewrite|select\s+all|wipe|change\s+it\s+to)\b",
    re.I,
)
_DISCARD_CONTROL = re.compile(
    r"\b(?:close|discard|don'?t\s+save|do\s+not\s+save|cancel|exit|quit)\b",
    re.I,
)


@dataclass(frozen=True)
class SelectionGuardResult:
    action: str  # allow | skip | confirm
    reason: str = ""


def check_selection_guard(
    cmd: Command,
    task: str,
    selection: SelectionInfo | None,
) -> SelectionGuardResult:
    """Protect user text from accidental overwrite or draft loss before acting."""
    if selection is None or selection.is_password:
        return SelectionGuardResult("allow")

    if selection.has_selection and selection.selection_len > 0:
        if cmd.verb == "type" or (
            cmd.verb == "press" and set(cmd.args.get("keys") or ()) <= {"return", "enter", "delete", "backspace", "del"}
        ):
            if not _REPLACE_INTENT.search(task or ""):
                return SelectionGuardResult(
                    "skip",
                    f"Skipped {cmd.verb}: {selection.selection_len} characters are currently selected. "
                    "Move the cursor to the end (press End/Right) or click the target field so existing text is not overwritten.",
                )

    if cmd.verb in {"click", "double"} and cmd.control and _DISCARD_CONTROL.search(cmd.control):
        if selection.is_multiline and selection.text_len >= 40:
            return SelectionGuardResult(
                "confirm",
                f"closing or discarding a non-empty draft ({selection.text_len} characters)",
            )

    return SelectionGuardResult("allow")


# ------------------------------------------------------- PlannerPicturePolicy
_VISUAL_OR_SPATIAL = re.compile(
    r"\b(?:"
    r"red|blue|green|yellow|orange|purple|pink|black|white|gray|grey|dark|light|bright|color|colour|"
    r"left|right|top|bottom|upper|lower|middle|center|centre|corner|above|below|under|beside|next\s+to|near|"
    r"first|second|third|fourth|fifth|last|1st|2nd|3rd|"
    r"icon|logo|image|picture|photo|video|chart|graph|map|avatar|thumbnail|badge|dot|circle|square|arrow|"
    r"this|that|these|those|here|there|it|"
    r"look|see|read|what|describe|summarize|summarise|tell\s+me|price|check|verify|scroll|drag|zoom|inspect"
    r")\b",
    re.I,
)
_SIMPLE_CLICK_REQUEST = re.compile(
    r"^(?:please\s+)?(?:click|press|tap|select|toggle|open|check|uncheck)\s+(?:on\s+)?(?:the\s+)?(.+?)(?:\s+(?:button|link|tab|checkbox|switch|option|menu|item))?$",
    re.I,
)


def _norm_label(text: str) -> str:
    return re.sub(r"[^\w\s]+", " ", (text or "").lower()).strip()


def should_skip_image(
    task: str,
    spots: dict[int, Spot],
    *,
    has_extra_images: bool = False,
) -> bool:
    """Strict whitelist: skip sending the JPEG ONLY when the task names ONE unique
    visible control and contains zero visual/spatial/deictic terms."""
    if has_extra_images or not spots or not task:
        return False
    cleaned = task.strip().rstrip(".!?")
    if _VISUAL_OR_SPATIAL.search(cleaned):
        return False
    m = _SIMPLE_CLICK_REQUEST.match(cleaned)
    if not m:
        return False
    want = _norm_label(m.group(1))
    if not want or len(want) < 2:
        return False
    exact = [s for s in spots.values() if _norm_label(s.name) == want]
    if len(exact) == 1:
        return True
    if exact:
        return False  # ambiguous duplicate label -> need the picture!
    words = set(want.split())
    if len(words) >= 2 or len(want) >= 4:
        matches = [s for s in spots.values() if words <= set(_norm_label(s.name).split())]
        if len(matches) == 1:
            return True
    return False
