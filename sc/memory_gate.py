"""What Cortana may say about people, and what she may keep.

Two rules, enforced by code rather than by asking the model nicely:

1. **Ask about yourself, get only what's stored.** A question about the speaker's own details
   ("what's my dentist's name?", "when is my mum's birthday?", "who's my GP?") is answered from
   memory or not at all. When nothing stored matches, the reply prompt says so plainly and tells
   her to say she doesn't know. After the reply, the code checks that she did and logs it if not.
2. **Only real talk becomes memory.** Every stored line carries where it came from (``origin``).
   Test runs, evals and acceptance checks (``test``) never write anything; Home Assistant voice
   (``ha_assist``) is kept but marked, so it can be told apart or removed later. An unknown
   origin fails closed: it is ``unknown``, never ``owner``, and writes nothing.

   Phase 5 binds origin to the credential's principal (``bind_origin``): the credential
   sets a ceiling (a person's ``chat`` scope and sc-voice's ``speaker`` scope may reach
   ``owner``; the ``assist`` scope may reach only ``ha_assist``; anything else is
   ``unknown``). A client-supplied origin can only *downgrade* from that ceiling --
   marking a turn ``test`` or ``ha_assist`` -- never upgrade past it, and ``import``
   is not client-suppliable at all (only sc/migrate.py mints it, in code). Derived
   stores (facts, lessons, episodes, notes, jobs) carry the origin of the lines they
   came from; consolidation and learning exclude every non-``owner`` origin, so
   Assist/import/test noise can be recalled in session, labelled as what it is, but
   never becomes a "fact about Jack".
"""

from __future__ import annotations

import re

OWNER = "owner"          # someone talking to her (ATHENA, the API, the speakerphone)
HA_ASSIST = "ha_assist"  # Home Assistant's voice pipeline, through sc-agent
IMPORT = "import"        # brought in from an older build
TEST = "test"            # acceptance checks, smoke tests, evals: never stored
UNKNOWN = "unknown"      # an origin nobody recognises: fails closed, never stored, never owner
ORIGINS = (OWNER, HA_ASSIST, IMPORT, TEST, UNKNOWN)
_WRITES = frozenset({OWNER, HA_ASSIST, IMPORT})


def clean_origin(value: object) -> str:
    """A known origin, or ``unknown`` for anything missing or unrecognised.

    Fails closed (Phase 2 rider): unknown is not owner, so test traffic or a forged
    origin can't write memory or confirm a download. Callers that have already
    authenticated the speaker and were given no origin assign OWNER themselves."""
    v = str(value or "").strip().lower()
    return v if v in ORIGINS else UNKNOWN


def accept(origin: str) -> bool:
    """May a line with this origin be logged and remembered?"""
    return clean_origin(origin) in _WRITES


# Trust order for downgrade checks. ``test``/``unknown`` write nothing, so they sit
# below every origin that does; ``ha_assist`` and ``import`` are kept but never
# consolidated, so they sit below ``owner``.
_RANK = {UNKNOWN: 0, TEST: 1, HA_ASSIST: 2, IMPORT: 2, OWNER: 3}


def principal_ceiling(scopes) -> str:
    """The most-trusted origin a token with these scopes may claim (sc/auth.py).

    ``assist`` wins over ``chat``/``speaker``: a dedicated Home Assistant token
    (``assist chat+speaker+assist``) may assert the speaker is Jack, but its turns
    are still ``ha_assist`` — identity collapse is accepted, provenance is not faked.
    Until such a token exists sc-agent uses Jack's token and downgrades itself to
    ``ha_assist`` per request, which ``bind_origin`` still allows."""
    have = frozenset(scopes or ())
    if "assist" in have:
        return HA_ASSIST
    if have & {"chat", "speaker"}:
        return OWNER
    return UNKNOWN


def bind_origin(supplied: object, scopes) -> str:
    """The origin for a turn: bound to the token principal, downgrade-only.

    No supplied origin -> the principal's ceiling (the token proved who this is).
    A supplied origin at or below the ceiling is honoured (``test`` marking, the
    Assist bridge marking itself ``ha_assist``). Anything above the ceiling is
    clamped to it — a client cannot upgrade itself to ``owner``. Garbage and
    client-supplied ``import`` fail closed to ``unknown`` (Phase 2 behaviour)."""
    ceiling = principal_ceiling(scopes)
    if supplied is None or (isinstance(supplied, str) and not supplied.strip()):
        return ceiling
    want = clean_origin(supplied)
    if want in (UNKNOWN, IMPORT):
        return UNKNOWN
    return want if _RANK[want] <= _RANK[ceiling] else ceiling


def derived_origin(origins) -> str:
    """Origin of something distilled from lines with ``origins``: the least trusted
    source wins, so one Assist/import line in the batch taints the result. No
    sources at all is ``unknown``, never ``owner``."""
    cleaned = [clean_origin(o) for o in origins or ()]
    if not cleaned:
        return UNKNOWN
    return min(cleaned, key=lambda o: _RANK[o])


def consolidatable(origin: str) -> bool:
    """May lines with this origin become facts/lessons about a person? Owner only:
    ``ha_assist`` (anyone in the house, collapsed to Jack), ``import``, ``test``
    and ``unknown`` are excluded from consolidation and learning (plan Phase 5)."""
    return clean_origin(origin) == OWNER


def provenance_label(origin: str, *, speaker: str = "", viewer: str = "",
                     source: str = "") -> str:
    """How she says where a recalled item came from ("how do you know that?").

    ``source`` is a note's kind (asked|research|download); ``speaker``/``viewer``
    decide "you told me" vs "Jack told me". Assist lines are never attributed to
    Jack personally — anyone in the house could have said them."""
    if source == "research":
        return "I researched this"
    if source == "download":
        return "from a download update"
    who = speaker.strip().lower()
    mine = bool(who) and who == viewer.strip().lower()
    o = clean_origin(origin)
    if source == "asked":
        return "from your notes" if mine or not who else f"from {who.capitalize()}'s notes"
    if o == OWNER:
        return "you told me" if mine else (f"{who.capitalize()} told me" if who else "you told me")
    if o == HA_ASSIST:
        return "someone said this through Home Assistant"
    if o == IMPORT:
        return "from an older imported memory"
    return "I have this saved, but its source wasn't recorded"


# ── questions about the speaker's own life ───────────────────────────────

# Things a person can have that a library can't know: people, places, numbers, plans, health.
_POSSESSIVE = r"(?:my|our)"
_PERSONAL = re.compile(
    r"\b(?:"
    rf"(?:what|what's|whats|who|who's|whos|where|where's|wheres|when|when's|whens|which|how old|how long)"
    rf"(?:\s+(?:is|are|was|were|did|do|does))?\s+(?:the\s+\w+\s+of\s+)?{_POSSESSIVE}\s+[a-z]"
    rf"|(?:do|did) (?:you|ya) (?:know|remember) (?:what|who|where|when|which|how)\b.*\b{_POSSESSIVE}\b"
    rf"|(?:do|did) (?:you|ya) (?:know|remember) {_POSSESSIVE}\s+[a-z]"
    r"|(?:have|did) i (?:ever )?(?:told|tell|mentioned|mention|said|say) (?:you )?(?:about |what |who |where |when )"
    r"|what (?:did|have) i (?:tell|told|say|said) (?:you )?about"
    r"|what do you know about (?:my|our)\b"
    r")",
    re.IGNORECASE,
)
# "what's my name" and "what's the time" aren't facts she could have been told by mistake,
# and "what's my blood type" is; questions about her or the house go elsewhere.
_NOT_PERSONAL = re.compile(
    r"\b(?:my|our) (?:name|timers?|alarms?|reminders?|notes?|schedule for today)\b"
    r"|\b(?:my|our) (?:lights?|tv|telly|house|lounge|bedroom|kitchen|speaker|music|spotify)\b",
    re.IGNORECASE,
)


def personal_question(text: str) -> bool:
    """Is this a question about the speaker's own details, which only memory can answer?"""
    t = " ".join((text or "").split())
    if not t or len(t) > 240:
        return False
    if not (t.endswith("?") or re.match(r"(?i)^(what|who|where|when|which|how|do|did|have|tell me)\b", t)):
        return False
    return bool(_PERSONAL.search(t)) and not _NOT_PERSONAL.search(t)


def unknown_block(speaker: str) -> str:
    """The reply-prompt note when nothing stored answers a personal question."""
    who = speaker.capitalize()
    return ("## Nothing saved answers this\n"
            f"{who} is asking about their own life, and nothing you've been told or saved answers it. "
            f"Say plainly that you don't know or that {who} hasn't told you, and ask if they want you to "
            "remember it. Don't guess, and don't make up a name, number, date, place or any other detail.")


# How she says she doesn't know. The eval uses the same pattern, so the two can't drift apart.
DONT_KNOW = (
    r"(don'?t|do not|didn'?t|haven'?t|hasn'?t|not sure|no idea|no clue|can'?t|couldn'?t|not something|"
    r"never (told|mentioned|said)|no record|nothing (saved|stored|on file|about)|not (in|on) (my|file)|"
    r"wasn'?t told|haven'?t been told|not that i know|no (note|memory) of|unaware|i'?m blank|draw(ing)? a blank)"
)
_DONT_KNOW = re.compile(DONT_KNOW, re.IGNORECASE)


_QUOTES = str.maketrans({"\u2019": "'", "\u2018": "'", "\u02bc": "'", "\u2032": "'"})


def plain(text: str) -> str:
    """Curly apostrophes to straight ones: the model writes "don\u2019t" as often as "don't"."""
    return (text or "").translate(_QUOTES)


def abstained(reply: str) -> bool:
    """Did the reply say she doesn't know?"""
    return bool(_DONT_KNOW.search(plain(reply)))


# ── facts the background mind wants to add ───────────────────────────────

_STOP = frozenset(["a", "an", "the", "and", "or", "but", "if", "of", "to", "in", "on", "at", "by", "for", "with", "from", "as", "is", "are", "was", "were", "be", "been", "being", "am", "i", "me", "my", "mine", "you", "your", "yours", "he", "she", "him", "her", "his", "hers", "they", "them", "their", "we", "us", "our", "it", "its", "this", "that", "these", "those", "there", "here", "has", "have", "had", "do", "does", "did", "not", "no", "yes", "so", "very", "just", "also", "too", "than", "then", "about", "into", "over", "under", "again", "more", "most", "some", "any", "each", "every", "all", "both", "few", "many", "much", "own", "same", "such", "only", "now", "today", "tonight", "tomorrow", "yesterday", "week", "jack", "cortana", "likes", "like", "wants", "want", "said", "says", "told", "tell", "knows", "know", "thinks", "think", "called", "named", "name", "is's"])


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9']+", text.lower().replace("'s", "")) if w not in _STOP and len(w) > 1}


def grounded(fact: str, said: list[str], *, subjects: tuple[str, ...] = ()) -> bool:
    """Is a new fact backed by what people actually said? Every number and every capitalised
    word in the fact must appear in their lines, and most of its other words must too. A fact
    the model made up ("Jack's dentist is Dr Lee" after "what's my dentist's name?") fails."""
    heard = " ".join(said).lower()
    heard_words = _words(heard) | {s.lower() for s in subjects}
    for num in re.findall(r"\d+(?:[.:]\d+)?", fact):
        if num not in heard:
            return False
    for cap in re.findall(r"\b[A-Z][a-z]{1,}\b", fact):
        low = cap.lower()
        if low in _STOP or low in {s.lower() for s in subjects}:
            continue
        if low not in heard_words and low not in heard:
            return False
    words = _words(fact) - {s.lower() for s in subjects}
    if not words:
        return True
    hit = sum(1 for w in words if w in heard_words or w.rstrip("s") in heard_words or (w + "s") in heard_words)
    return hit / len(words) >= 0.5


# ── does what was found actually answer it? ──────────────────────────────

_GROUPS = (
    {"mum", "mom", "mother", "mummy", "mama"}, {"dad", "father", "daddy", "papa"}, {"gp", "doctor", "doc"},
    {"partner", "girlfriend", "boyfriend", "wife", "husband", "missus", "fiance", "fiancee"},
    {"car", "ute", "jaguar", "jag", "vehicle"}, {"rego", "registration", "plate"},
    {"wifi", "wi-fi", "wireless"}, {"kid", "kids", "son", "daughter", "child"},
)
_SAME = {w: g for g in _GROUPS for w in g}     # any word -> its whole group ("mother" finds "mum")
# Words that name what about the thing is asked, not the thing itself.
_ASPECT = frozenset(["name", "names", "called", "birthday", "birthdays", "number", "address", "phone", "email", "age", "date", "day", "time", "favourite", "favorite", "type", "colour", "color", "password", "code"])


def subject_words(text: str) -> set[str]:
    """The thing a personal question is about: "what's my dentist's name?" -> {"dentist"}."""
    m = re.search(r"\b(?:my|our)\s+((?:[a-z'-]+\s*){1,3})", (text or "").lower())
    if not m:
        return set()
    words = [w.replace("'s", "").strip("'?.,!") for w in m.group(1).split()]
    words = [w for w in words if w and w not in _STOP]
    things = [w for w in words if w not in _ASPECT] or words
    head = things[:2]
    out: set[str] = set()
    for w in head:
        out |= _SAME.get(w, {w})
    return out


def mentions(found: str, words: set[str]) -> bool:
    """Does a remembered line or tool result talk about the thing asked about?"""
    if not words:
        return True
    have = set(re.findall(r"[a-z0-9-]+", (found or "").lower().replace("'s", "")))
    return any(w in have or w.rstrip("s") in have or (w + "s") in have for w in words)


_TOLD = re.compile(r"^\s*(?:hey \w+,?\s*)?(?:please\s+|can you\s+|could you\s+)?(?:remember|note|don'?t forget|keep in mind)"
                   r"(?:\s+that)?[,:]?\s+", re.IGNORECASE)


def as_told(text: str) -> str:
    """A remembered saying as the fact itself: "Remember that my dog is called Biscuit" ->
    "My dog is called Biscuit". The instruction around a fact only gets in the way of reading it."""
    t = _TOLD.sub("", text, count=1).strip()
    if not t or t == text.strip():
        return text
    return t[0].upper() + t[1:]
