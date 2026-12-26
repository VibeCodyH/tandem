"""Decide what a spoken phrase means before anything acts on it.

Pure logic: no audio, no Qt, no input. The desktop engine asks `route()` about
every transcript and does what the returned Intent says. The rules exist so a
person who cannot touch the computer can always stop it, answer it, silence it
and bring it back, and so that room noise cannot drive it:

- Working on a task: only stop, answers and "Tandem, ..." count.
- A confirmation is open: only a deliberate phrase approves it.
- Asleep: only the wake phrase counts.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import re

NAME = "tandem"

STOP = {
    "stop", "stop it", "stop that", "stop now", "stop stop", "stop stop stop", "please stop", "cancel",
    "stop scrolling", "cancel that", "cancel it", "abort", "halt", "cancel cancel", "never mind", "nevermind", "emergency stop",
}
# A bare "yes" is left out on purpose: a television says it all day, and here
# it would approve a purchase. "Tandem, yes" works, and anyone who wants the
# short form can add the correction "yes" -> "confirm".
CONFIRM = {
    "confirm", "confirm it", "confirm that", "yes confirm", "yes i am sure", "yes i'm sure", "i am sure", "i'm sure",
    "yes do it", "yes allow it", "allow it", "approve it",
}
CONFIRM_BY_NAME = CONFIRM | {"yes", "yes please", "go ahead", "do it", "allow", "approve", "okay", "ok"}
CONFIRM_VERB_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pay", re.compile(r"\b(?:pay|payment|buy|purchase|checkout|order|charge|transfer|wire|donate|withdraw|refund)\b", re.I)),
    ("delete", re.compile(r"\b(?:delete|remove|erase|trash|wipe|destroy|format|uninstall|drop|discard|permanently)\b", re.I)),
    ("send", re.compile(r"\b(?:send|post|tweet|publish|broadcast|submit|reply|forward)\b", re.I)),
)
CONFIRM_VERB_SYNONYMS: dict[str, set[str]] = {
    "send": {"send", "send it", "post", "post it", "submit", "submit it", "publish", "publish it"},
    "pay": {"pay", "pay it", "buy", "buy it", "purchase", "purchase it", "order", "order it", "checkout"},
    "delete": {"delete", "delete it", "remove", "remove it", "erase", "erase it", "trash", "trash it", "discard", "discard it"},
}
_CONFIRM_VERB_PREFIX = re.compile(
    r"^(?:(?:yes|confirm|yes confirm|yes please|go ahead|ok|okay|approve|allow|do)(?: and)?\s+)+(.+)$"
)
NO = {"no", "no thanks", "no stop", "no don't", "don't", "don't do it", "do not", "deny", "reject"}
WAKE = {"wake up", "tandem wake up", "wake up tandem", "hey tandem", "tandem wake", "start listening"}
# Words after "go to sleep" are you turning to a person: "go to sleep hey Bob".
SLEEP = re.compile(r"^(?:go to sleep\b.*|stop listening|sleep mode)$")
MIC_OFF = {"turn off mic", "turn off the mic", "turn off microphone", "turn off the microphone", "mic off", "microphone off"}
DICTATE = {"start dictation", "start dictating", "dictate", "take dictation", "dictation mode"}
END_DICTATION = {"stop dictation", "stop dictating", "end dictation", "done dictating", "command mode"}
SCRATCH = {"scratch that", "take that back"}
NEW_LINE = {"new line": 1, "newline": 1, "next line": 1, "new paragraph": 2}
# While dictating, "cancel" or "never mind" are words to type. These are not.
STOP_TYPING = re.compile(r"^(?:please )?stop(?: stop| now| it| please)*$|^emergency stop$")
FASTER, SLOWER = {"faster", "speed up", "go faster"}, {"slower", "slow down", "go slower"}
SCROLLING = re.compile(r"^(?:start|keep|continue) scrolling(?: (down|up|left|right))?$")
HELP = {"what can i say", "help", "show commands", "show help", "list commands"}
REPEAT = {"again", "do that again", "repeat", "repeat that", "one more time", "same again"}
STEER_PREFIX = re.compile(r"^(?:wait|actually|no|instead)\b[\s,]+(.+)", re.I)
HESITATION = re.compile(r"^(?:(?:um+|uh+|er+|erm|hmm+|mm+)\b[\s,.]*)+", re.I)
FILLER = re.compile(r"^(?:(?:um+|uh+|er+|erm|hmm+|mm+|so|well|okay|ok|now)\b[\s,.]+)+", re.I)

_UNITS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19,
}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90}
# What recognisers write for a lone spoken digit. Only used where a number is
# the only thing that makes sense ("click ate").
_HOMOPHONES = {"won": 1, "to": 2, "too": 2, "tree": 3, "free": 3, "for": 4, "fore": 4, "ate": 8, "tin": 10}
MAX_REPEAT = 20

HELP_TOPICS: list[tuple[str, list[str]]] = [
    ("Any time", ["stop", "go to sleep", "wake up", "what can I say", "turn off the microphone"]),
    ("Click things", ["click Save", "show numbers", "7", "right click 7", "double click 7", "drag 3 to 7", "always show numbers", "hide numbers"]),
    ("Click anywhere", ["show grid", "5", "back", "click", "mark, then drag"]),
    ("Move around", ["scroll down", "start scrolling down", "faster", "slower", "page down", "go back", "next tab", "switch window"]),
    ("Open", ["open YouTube", "open files", "google red pandas", "search YouTube for lo-fi"]),
    ("Write", ["type hello", "start dictation", "new line", "scratch that", "stop dictation", "press enter", "press control C", "undo that"]),
    ("Again", ["again", "do that 3 times", "scroll down twice"]),
    ("When I ask first", ["confirm", "no"]),
    ("While I am working", ["stop", "Tandem, open my mail instead"]),
]


def required_confirm_verb(action: str) -> str | None:
    """Return the high-risk action verb family (`send` | `pay` | `delete`) for a confirmation, if any."""
    text = clean(action or "")
    for verb, pat in CONFIRM_VERB_PATTERNS:
        if pat.search(text):
            return verb
    return None


def _matches_confirm_verb(said: str, confirm_verb: str | None) -> bool | None:
    """Check a verb-named approval phrase like `yes, send` or `confirm delete`.

    Returns:
      - True if the speaker explicitly named a matching verb for `confirm_verb`.
      - False if the speaker explicitly named a DIFFERENT high-risk verb (mismatch!).
      - None if the utterance is not a verb-named approval phrase.
    """
    if not confirm_verb:
        return None
    m = _CONFIRM_VERB_PREFIX.match(said)
    if not m:
        return None
    tail = m.group(1).strip()
    if tail in CONFIRM_VERB_SYNONYMS.get(confirm_verb, set()):
        return True
    for other, syns in CONFIRM_VERB_SYNONYMS.items():
        if other != confirm_verb and tail in syns:
            return False
    return None


def clean(text: str) -> str:
    """Lowercase, no edge punctuation, single spaces: the form phrases are compared in."""
    t = text.lower().replace("\u2019", "'")
    t = re.sub(r"[.,!?;:\"\u201c\u201d\u2026]+(?=\s|$)", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def parse_number(text: str, *, sounds_like: bool = True) -> int | None:
    """"7", "seven", "forty two", "forty-two", "one hundred and five" -> int, else None.
    `sounds_like` also takes "for" for 4, which is only safe where a number is due."""
    t = clean(text).replace("-", " ")
    if not t:
        return None
    if re.fullmatch(r"\d{1,4}", t):
        return int(t)
    if t in _HOMOPHONES:
        return _HOMOPHONES[t] if sounds_like else None
    words = [w for w in t.split() if w != "and"]
    hundreds = 0
    if "hundred" in words:
        i = words.index("hundred")
        head, words = words[:i], words[i + 1 :]
        if head in ([], ["a"]):
            hundreds = 100
        elif len(head) == 1 and 1 <= _UNITS.get(head[0], 0) <= 9:
            hundreds = _UNITS[head[0]] * 100
        else:
            return None
    if not words:
        return hundreds or None
    if len(words) == 1:
        n = _UNITS.get(words[0], _TENS.get(words[0]))
        return None if n is None else hundreds + n
    if len(words) == 2 and words[0] in _TENS and 1 <= _UNITS.get(words[1], 0) <= 9:
        return hundreds + _TENS[words[0]] + _UNITS[words[1]]
    return None


def digits(text: str) -> str:
    """Number words as digits: "button twenty two" -> "button 22". A recogniser
    writes either, and so do the names of buttons."""
    out: list[str] = []
    for word in text.split():
        unit = _UNITS.get(word)
        if unit is not None and 1 <= unit <= 9 and out and out[-1] in _TENS:
            out[-1] = str(_TENS[out[-1]] + unit)
        else:
            out.append(word)
    return " ".join(str(_UNITS.get(w, _TENS.get(w, w))) for w in out)


def parse_times(text: str) -> int | None:
    """"three times" -> 3, "twice" -> 2."""
    t = clean(text)
    if t in {"once", "twice"}:
        return 1 if t == "once" else 2
    m = re.fullmatch(r"(.+) times?", t)
    return parse_number(m.group(1)) if m else None


@dataclass
class Intent:
    # command | stop | yes | no | sleep | wake | mic_off | help | repeat | scratch | scroll |
    # speed | dictate | end_dictation | type | new_line | ignore
    kind: str
    text: str = ""  # command: what to run; ignore: why
    count: int = 1  # repeat, new_line; speed: +1 or -1


@dataclass
class HandsFree:
    # Words the recogniser gets wrong for this speaker: {"what it writes": "what I mean"}.
    corrections: dict[str, str] = field(default_factory=dict)
    asleep: bool = False
    dictating: bool = False

    def correct(self, text: str) -> str:
        """Apply the speaker's own corrections as whole words, longest first."""
        for heard in sorted(self.corrections, key=len, reverse=True):
            if heard.strip():
                meant = self.corrections[heard]
                text = re.sub(rf"(?<!\w){re.escape(heard.strip())}(?!\w)", lambda _m: meant, text, flags=re.I)
        return text

    def route(
        self,
        transcript: str,
        *,
        busy: bool = False,
        confirming: bool = False,
        scrolling: bool = False,
        confirm_verb: str | None = None,
        require_verb: bool = False,
    ) -> Intent:
        text = self.correct(transcript.strip())
        said = clean(text)
        if not said:
            return Intent("ignore", "nothing heard")

        # A way out of a sentence that went wrong (Talon's rule).
        if said.endswith(" cancel cancel"):
            return Intent("ignore", "you cancelled that")
        if self.asleep:
            from .audio.wakeword import split_single_breath_wake

            woke, trailing = split_single_breath_wake(text)
            if woke or said in WAKE:
                return Intent("wake", trailing)
            return Intent("ignore", "asleep")

        if self.dictating and not confirming and not busy:
            core = FILLER.sub("", said)
            if core in END_DICTATION or STOP_TYPING.match(core) or said == f"{NAME} stop":
                return Intent("end_dictation")
            if said in SCRATCH:
                return Intent("scratch")
            if said in NEW_LINE:
                return Intent("new_line", count=NEW_LINE[said])
            if not re.match(rf"^(?:hey )?{NAME}\b", said) and not SLEEP.match(said) and core not in MIC_OFF:
                return Intent("type", text)

        # Only bare hesitation is dropped before consent counts.
        no_hesitation = HESITATION.sub("", said)
        consents = no_hesitation in CONFIRM
        verb_match = _matches_confirm_verb(no_hesitation, confirm_verb) if confirming else None
        said = FILLER.sub("", said) or said
        name = re.match(rf"^(?:hey |ok |okay )?{NAME}\b\s*", said)
        addressed = name is not None
        if name:
            said = said[name.end():]
            text = re.sub(rf"^\W*(?:\w+\W+)*?{NAME}\b[\s,.:!?]*", "", text, count=1, flags=re.I)
            if not said:
                return Intent("ignore", "just my name")
            if confirming and verb_match is None:
                verb_match = _matches_confirm_verb(said, confirm_verb)

        if addressed and said == "stopped":  # how "Tandem, stop" sometimes comes out
            said = "stop"
        if said in STOP and not (confirming and said in {"cancel", "cancel that", "cancel it", "never mind", "nevermind"}):
            return Intent("stop")
        if confirming:
            if verb_match is True:
                return Intent("yes")
            if verb_match is False:
                return Intent("ignore", f'say "yes, {confirm_verb}" or "no"')
            if consents or (addressed and said in CONFIRM_BY_NAME):
                if require_verb and confirm_verb:
                    return Intent("ignore", f'say "yes, {confirm_verb}" or "no"')
                return Intent("yes")
            if said in NO or said in STOP:
                return Intent("no")
        if SLEEP.match(said):
            return Intent("sleep")
        if said in MIC_OFF:
            return Intent("mic_off")
        if confirming:
            if require_verb and confirm_verb:
                return Intent("ignore", f'say "yes, {confirm_verb}" or "no"')
            return Intent("ignore", 'say "confirm" or "no"')
        if scrolling and said in FASTER | SLOWER:
            return Intent("speed", count=1 if said in FASTER else -1)
        if busy:
            if addressed:
                return Intent("command", text)
            sm = STEER_PREFIX.match(said)
            if sm and len(sm.group(1).split()) >= 2:
                steered = STEER_PREFIX.sub(r"\1", text, count=1).strip()
                return Intent("command", steered or sm.group(1))
            return Intent("ignore", "still working")
        if said in HELP:
            return Intent("help")
        if said in DICTATE:
            return Intent("dictate")
        if said in END_DICTATION:
            return Intent("end_dictation")
        if said in SCRATCH:
            return Intent("scratch")
        m = SCROLLING.match(said)
        if m:
            return Intent("scroll", m[1] or "down")
        if said in NEW_LINE:
            return Intent("new_line", count=NEW_LINE[said])
        if said in REPEAT:
            return Intent("repeat")
        m = re.fullmatch(r"(?:do|repeat) (?:that|it) (.+)", said)
        times = parse_times(m.group(1)) if m else None
        if times:
            return Intent("repeat", count=min(times, MAX_REPEAT))
        if said in WAKE or said in CONFIRM | NO:
            return Intent("ignore", "nothing to answer")
        return Intent("command", FILLER.sub("", text) or text)
