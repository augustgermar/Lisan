"""Voice-addressable agent names.

A Lisan agent may be spoken to: through a speech recognizer, by someone who is
tired, excited, mumbling or has an accent, possibly in a room where other
agents are listening. Its name is how it knows it was addressed. This module
builds names for that job and scores any name, generated or chosen, by how well
it does it.

* **Sound shape.** Open consonant-vowel syllables, stress on the next-to-last
  syllable (how most readers say an unfamiliar word anyway), ending on a, o or
  i. Only letters whose sound most readers agree on: no c, j, q, x, y, w or h,
  and no "ge"/"gi".
* **Weighted phonetic distance.** Sounds are compared by how they are made
  (manner, place, voicing; vowel height and backness), so b/p and m/n are near
  and b/l is far. The stressed vowel counts most: it is the loudest, longest
  part of the word and the last thing slurred speech loses.
* **Choice.** A name is the best of many digest-derived candidates: the one
  farthest from every name to avoid (the principal, people in the vault, other
  agents, wake words) that does not sound like an everyday word or a pair of
  frequent words run together ("them over" ~ "Temuva").
* **Matching.** :func:`match_addressee` turns a transcript into an addressee
  with a deterministic rule, so every agent that hears the same transcript
  against the same roster reaches the same decision without negotiating.

Pure standard library and deterministic: the same digest and the same avoid
list always give the same name. The design and its simulated-mishearing
evaluation are described in docs/agent_identity.md.
"""
from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from functools import lru_cache

# ── Sound inventory ──────────────────────────────────────────────────────────
# One character per sound; "S" is the "sh" sound.
CONS: dict[str, tuple[str, str, str, int, str, str]] = {
    #     spelling manner    place   voiced ipa  arpabet
    "p": ("p",  "stop",   "lab",  0, "p", "P"),
    "b": ("b",  "stop",   "lab",  1, "b", "B"),
    "t": ("t",  "stop",   "alv",  0, "t", "T"),
    "d": ("d",  "stop",   "alv",  1, "d", "D"),
    "k": ("k",  "stop",   "vel",  0, "k", "K"),
    "g": ("g",  "stop",   "vel",  1, "ɡ", "G"),
    "f": ("f",  "fric",   "lab",  0, "f", "F"),
    "v": ("v",  "fric",   "lab",  1, "v", "V"),
    "s": ("s",  "fric",   "alv",  0, "s", "S"),
    "z": ("z",  "fric",   "alv",  1, "z", "Z"),
    "S": ("sh", "fric",   "post", 0, "ʃ", "SH"),
    "m": ("m",  "nasal",  "lab",  1, "m", "M"),
    "n": ("n",  "nasal",  "alv",  1, "n", "N"),
    "l": ("l",  "liquid", "alv",  1, "l", "L"),
    "r": ("r",  "liquid", "post", 1, "ɹ", "R"),
}
VOW: dict[str, tuple[str, float, float, str, str, str]] = {
    #     spelling height back ipa  arpabet say-it
    "a": ("a", 0.0, 0.5, "ɑ", "AA", "ah"),
    "e": ("e", 0.5, 0.0, "ɛ", "EH", "eh"),
    "i": ("i", 1.0, 0.0, "i", "IY", "ee"),
    "o": ("o", 0.5, 1.0, "o", "OW", "oh"),
    "u": ("u", 1.0, 1.0, "u", "UW", "oo"),
}
SYMS = list(CONS) + list(VOW)
FINAL_VOWELS = ("a", "o", "i")

_MANNER_COST = {
    frozenset(("stop", "fric")): 0.5,
    frozenset(("stop", "nasal")): 0.6,
    frozenset(("nasal", "liquid")): 0.5,
}
_OTHER_MANNER_COST = 0.8
_PAIR_OVERRIDE = {frozenset("lr"): 0.2}   # l and r merge for many speakers
_INTERNAL_MIN_CONTRAST = 0.45             # consonants inside one name differ at least this much

_STRESSED_VOWEL_WEIGHT = 1.3
_UNSTRESSED_VOWEL_WEIGHT = 0.7
_CONSONANT_WEIGHT = 1.0

# Shared matching rule. Distances are normalized by the name's total weight.
ACCEPT = 0.26          # the best match must be at least this close
MARGIN = 0.07          # and beat the runner-up by at least this much
GROUP_ACCEPT = 0.16    # every additional name in one utterance must be this close

COMMON_WORD_FLOOR = {2: 0.29, 3: 0.34, 4: 0.37}   # names stay this far from everyday words
PHRASE_FLOOR = 0.28                               # ...and from two frequent words run together
AVOID_FLOOR = {2: 1.2, 3: 1.6, 4: 2.0}            # raw distance from every name to avoid
CANDIDATES_PER_SALT = 96
MAX_SALTS = 25
DEFAULT_SYLLABLES = 3

WAKE_WORDS = ("Alexa", "Siri", "Cortana", "Google", "Bixby", "Jarvis", "Computer", "Echo", "Amazon", "Lisan")
BROADCAST_PHRASES = ("everyone", "everybody", "all agents", "all of you", "you all", "y'all", "team", "agents")
BLOCKED_SUBSTRINGS = (
    "fuk", "sex", "tit", "pis", "dik", "nig", "fag", "rape", "nazi", "kike", "paki",
    "siri", "puta", "kaka", "pupu", "shit", "dum", "fat", "kil", "die",
)
# The most frequent spoken words. Pairs of these run together constantly.
GLUE_WORDS = """
the to you a and it i that of is in we he she they do go so no me my be on not have can what
this get just know like your will was for are with but all there them out up one now come see
look over here
""".split()
# Frequent conversational words a name must not sound like.
COMMON_WORDS = """
a about after again all also always am an and another any are around as ask at away back
be because been before being best better big both but by call came can come could day did
do does done down each even every few find first for from get give go going good got great
had has have he hello help her here him his how i if in into is it its just keep know last
leave left let like little long look made make man many may me might more most much must my
need never new next no not now of off oh okay old on once one only or other our out over own
part people place play please put really right said same say see she should show so some
something still stop such sure take tell than thank thanks that the their them then there
these they thing think this those though three through time to today together tomorrow too
try turn two under up us use very wait want was water way we well went were what when where
which while who why will with without work would yeah year yes yet you your
hey hi hiya hola ciao bye sorry maybe really totally later honey baby buddy mommy daddy mama
papa kitty doggy lady body party family pretty ready city story every many money coffee pizza
banana tomato potato hello video radio camera data sofa motor music light lights kitchen
dinner lunch breakfast phone remote window door table chair garden tonight morning evening
nobody somebody anybody okay alright gotta gonna wanna lemme gimme dunno whatever totally
seriously actually basically literally honestly probably definitely exactly perfect awesome
amazing hungry tired lazy crazy silly funny pillow blanket tomorrow yesterday monday friday
saturday sunday america canada mexico china india paris london tokyo
""".split()


def _sub_cost(a: str, b: str) -> float:
    if a == b:
        return 0.0
    if a in CONS and b in CONS:
        if frozenset((a, b)) in _PAIR_OVERRIDE:
            return _PAIR_OVERRIDE[frozenset((a, b))]
        _, ma, pa, va, *_ = CONS[a]
        _, mb, pb, vb, *_ = CONS[b]
        manner = 0.0 if ma == mb else _MANNER_COST.get(frozenset((ma, mb)), _OTHER_MANNER_COST)
        return min(1.0, manner + (0.3 if pa != pb else 0.0) + (0.2 if va != vb else 0.0))
    if a in VOW and b in VOW:
        _, ha, ba, *_ = VOW[a]
        _, hb, bb, *_ = VOW[b]
        return max(0.3, 0.6 * math.hypot(ha - hb, ba - bb))
    return 1.0


_SUB = {(a, b): _sub_cost(a, b) for a in SYMS for b in SYMS}
_INDEL = {s: (0.6 if s in CONS else 0.8) for s in SYMS}

Syllables = tuple[tuple[str, str], ...]


# ── Name forms ───────────────────────────────────────────────────────────────
def stress_index(syls: Syllables) -> int:
    return max(0, len(syls) - 2)


def tokens_of(syls: Syllables) -> tuple[str, ...]:
    return tuple(sym for syl in syls for sym in syl)


def weights_of(syls: Syllables) -> tuple[float, ...]:
    stressed = stress_index(syls)
    out: list[float] = []
    for index, _ in enumerate(syls):
        out.append(_CONSONANT_WEIGHT)
        out.append(_STRESSED_VOWEL_WEIGHT if index == stressed else _UNSTRESSED_VOWEL_WEIGHT)
    return tuple(out)


def spell(syls: Syllables) -> str:
    return "".join(CONS[c][0] + VOW[v][0] for c, v in syls).capitalize()


def say_it(syls: Syllables) -> str:
    """Respelling for humans, stressed syllable in capitals: ``koh-DAH-mee``."""
    stressed = stress_index(syls)
    parts = []
    for index, (c, v) in enumerate(syls):
        part = CONS[c][0] + VOW[v][5]
        parts.append(part.upper() if index == stressed else part)
    return "-".join(parts)


def ipa(syls: Syllables) -> str:
    stressed = stress_index(syls)
    return "".join(("ˈ" if i == stressed else "") + CONS[c][4] + VOW[v][3] for i, (c, v) in enumerate(syls))


def arpabet(syls: Syllables) -> str:
    """CMUdict-style pronunciation, for speech recognizer and TTS lexicons."""
    stressed = stress_index(syls)
    return " ".join(f"{CONS[c][5]} {VOW[v][4]}{1 if i == stressed else 0}" for i, (c, v) in enumerate(syls))


def parse_name(name: str) -> Syllables | None:
    """Syllables of a callsign-shaped name, or None for any other name."""
    lowered = (name or "").strip().lower()
    found = re.findall(r"(sh|[bdfgklmnprstvz])([aeiou])", lowered)
    if not found or "".join(c + v for c, v in found) != lowered:
        return None
    return tuple(("S" if c == "sh" else c, v) for c, v in found)


# ── Letters to sounds, for transcripts and ordinary names ────────────────────
_G2P_RULES = [
    (r"tion|sion", "Sen"), (r"ph", "f"), (r"sh", "S"), (r"ch", "tS"), (r"th", "t"),
    (r"ck", "k"), (r"qu", "ku"), (r"x", "ks"), (r"c(?=[eiy])", "s"), (r"c", "k"),
    (r"j", "d"), (r"wh", "u"), (r"ee|ea|ie|ey$", "i"), (r"oo|ou|ew|ue", "u"),
    (r"oa|ow|oe", "o"), (r"ai|ay|ei", "e"), (r"au|aw", "o"), (r"er$", "a"),
    (r"y", "i"), (r"w", "u"), (r"h", ""), (r"q", "k"),
]


@lru_cache(maxsize=8192)
def g2p(word: str) -> tuple[str, ...]:
    """Rough English spelling to sound symbols. Good enough to compare names."""
    w = re.sub(r"'s$", "", (word or "").lower())
    w = re.sub(r"[^a-z]", "", w)
    if len(w) > 3 and re.search(r"[^aeiou]e$", w):
        w = w[:-1]                                   # silent final e
    for pattern, repl in _G2P_RULES:
        w = re.sub(pattern, repl, w)
    out: list[str] = []
    for ch in w:
        if (ch in CONS or ch in VOW) and (not out or out[-1] != ch):
            out.append(ch)
    return tuple(out)


def sounds_of(name: str) -> tuple[tuple[str, ...], tuple[float, ...]]:
    """Sound tokens and weights for any name. Multi-word names run together."""
    syls = parse_name(name)
    if syls is not None:
        return tokens_of(syls), weights_of(syls)
    tokens: tuple[str, ...] = ()
    for word in re.findall(r"[a-z']+", (name or "").lower()):
        tokens += g2p(word)
    return tokens, tuple(1.0 for _ in tokens)


# ── Distance ─────────────────────────────────────────────────────────────────
def weighted_distance(heard: Sequence[str], target: Sequence[str], weights: Sequence[float]) -> float:
    """Edit distance from heard sounds to a target name, weighted by target importance."""
    previous = [0.0]
    for j, sym in enumerate(target):
        previous.append(previous[-1] + weights[j] * _INDEL[sym])
    for h in heard:
        current = [previous[0] + _INDEL[h]]
        for j, sym in enumerate(target):
            current.append(min(
                previous[j + 1] + _INDEL[h],                 # an extra sound was heard
                current[j] + weights[j] * _INDEL[sym],        # a sound of the name was lost
                previous[j] + weights[j] * _SUB[(h, sym)],    # a sound was heard as another
            ))
        previous = current
    return previous[-1]


def mutual_distance(a: str, b: str) -> float:
    """Symmetric phonetic distance between two names."""
    at, aw = sounds_of(a)
    bt, bw = sounds_of(b)
    if not at or not bt:
        return 9.0
    return (weighted_distance(at, bt, bw) + weighted_distance(bt, at, aw)) / 2


# ── Candidate filters ────────────────────────────────────────────────────────
_COMMON_TOKENS = tuple(t for t in {g2p(w) for w in COMMON_WORDS} if t)


@lru_cache(maxsize=1)
def _common_pairs() -> tuple[tuple[str, ...], ...]:
    short = [g2p(w) for w in GLUE_WORDS]
    return tuple(sorted({a + b for a in short for b in short if a and b and 3 <= len(a + b) <= 10}))


@lru_cache(maxsize=1)
def _dictionary() -> frozenset[str]:
    words = set(COMMON_WORDS)
    for candidate in ("/usr/share/dict/words", "/usr/dict/words"):
        try:
            with open(candidate, encoding="utf-8", errors="ignore") as handle:
                words |= {line.strip().lower() for line in handle}
            break
        except OSError:
            continue
    return frozenset(words)


def _nearest_common(tokens, weights) -> tuple[float, str]:
    total = sum(weights) or 1.0
    best = (9.0, "")
    for word in COMMON_WORDS:
        heard = g2p(word)
        if heard:
            d = weighted_distance(heard, tokens, weights) / total
            if d < best[0]:
                best = (d, word)
    return best


def _clear_of_common_words(syls: Syllables) -> bool:
    tokens, weights = tokens_of(syls), weights_of(syls)
    total = sum(weights)
    floor = COMMON_WORD_FLOOR[len(syls)]
    return all(weighted_distance(word, tokens, weights) / total >= floor for word in _COMMON_TOKENS)


def _clear_of_phrases(syls: Syllables) -> bool:
    tokens, weights = tokens_of(syls), weights_of(syls)
    limit = PHRASE_FLOOR * sum(weights)
    size = len(tokens)
    return all(weighted_distance(pair, tokens, weights) >= limit
               for pair in _common_pairs() if abs(len(pair) - size) <= 2)


def build_candidate(digest_hex: str, syllables: int = DEFAULT_SYLLABLES) -> Syllables:
    """Spend a digest on the choices that make one name."""
    value = int(digest_hex, 16)
    syls: list[tuple[str, str]] = []
    for position in range(syllables):
        last = position == syllables - 1
        pool = [c for c in CONS if all(_SUB[(c, used)] >= _INTERNAL_MIN_CONTRAST for used, _ in syls)]
        value, index = divmod(value, len(pool))
        consonant = pool[index]
        vowels = [v for v in (FINAL_VOWELS if last else tuple(VOW)) if not syls or v != syls[-1][1]]
        if consonant == "g":
            vowels = [v for v in vowels if v not in "ei"]   # "ge"/"gi" read as j
        value, index = divmod(value, len(vowels))
        syls.append((consonant, vowels[index]))
    return tuple(syls)


# ── Choosing a name ──────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Callsign:
    name: str
    say_it: str
    ipa: str
    arpabet: str
    salt: int
    nearest_avoid: float     # raw distance to the closest name it had to avoid


def _avoid_sounds(avoid: Iterable[str]) -> list[tuple[tuple[str, ...], tuple[float, ...]]]:
    out = []
    seen: set[str] = set()
    for name in list(WAKE_WORDS) + list(BROADCAST_PHRASES) + [str(a) for a in avoid]:
        key = name.strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        tokens, weights = sounds_of(name)
        if tokens:
            out.append((tokens, weights))
    return out


def choose_callsign(digest_hex: str, avoid: Iterable[str] = (), syllables: int = DEFAULT_SYLLABLES) -> Callsign:
    """The best name a digest can buy: far from everything in ``avoid``,
    unlike everyday speech. Deterministic for a digest and avoid list."""
    if syllables not in AVOID_FLOOR:
        raise ValueError("syllables must be 2, 3 or 4")
    others = _avoid_sounds(avoid)
    floor = AVOID_FLOOR[syllables]
    best: tuple[float, Syllables, int] | None = None
    for salt in range(MAX_SALTS):
        scored: list[tuple[float, str, Syllables]] = []
        for i in range(CANDIDATES_PER_SALT):
            digest = hashlib.sha256(f"lisan-callsign:v1:{digest_hex}:{salt}:{i}".encode()).hexdigest()
            syls = build_candidate(digest, syllables)
            name = spell(syls).lower()
            if any(bad in name for bad in BLOCKED_SUBSTRINGS) or name in _dictionary():
                continue
            if not _clear_of_common_words(syls):
                continue
            tokens, weights = tokens_of(syls), weights_of(syls)
            nearest = min(
                ((weighted_distance(tokens, ot, ow) + weighted_distance(ot, tokens, weights)) / 2
                 for ot, ow in others),
                default=9.0,
            )
            scored.append((nearest, digest, syls))
        # Farthest first; the phrase check is the slow one, so it runs lazily.
        scored.sort(key=lambda item: (-min(item[0], 1.5 * floor), item[1]))
        pick = next((item for item in scored if _clear_of_phrases(item[2])), None)
        if pick is None:
            continue
        if best is None or pick[0] > best[0]:
            best = (pick[0], pick[2], salt)
        if pick[0] >= floor:
            break
    if best is None:
        raise RuntimeError("could not build an acceptable name")
    nearest, syls, salt = best
    return Callsign(spell(syls), say_it(syls), ipa(syls), arpabet(syls), salt, round(min(nearest, 9.0), 3))


def verify_phrase(fingerprint: str) -> str:
    """Three two-syllable words derived from a key fingerprint. Two humans can
    read them to each other to confirm their agents hold the keys they think."""
    value = int(hashlib.sha256(f"lisan-verify:{fingerprint}".encode()).hexdigest(), 16)
    consonants, vowels = list(CONS), list(VOW)
    words = []
    for _ in range(3):
        syls = []
        for position in range(2):
            value, c = divmod(value, len(consonants))
            pool = list(FINAL_VOWELS) if position == 1 else vowels
            if consonants[c] == "g":
                pool = [v for v in pool if v not in "ei"]
            value, v = divmod(value, len(pool))
            syls.append((consonants[c], pool[v]))
        words.append(spell(tuple(syls)).lower())
    return "-".join(words)


# ── Assessing any name ───────────────────────────────────────────────────────
def assess_name(name: str, avoid: Iterable[str] = ()) -> list[str]:
    """Plain-language warnings about how well a name works when spoken.
    Empty means no problems found. Used for custom nicknames."""
    tokens, weights = sounds_of(name)
    if not tokens:
        return ["it has no letters a speech recognizer can match"]
    warnings: list[str] = []
    total = sum(weights)
    if len([t for t in tokens if t in VOW]) < 2:
        warnings.append("it is one syllable, so it is easy to miss and easy to trigger by accident")
    if name.strip().lower() in _dictionary():
        warnings.append("it is a dictionary word, so ordinary talk may include it")
    else:
        distance, word = _nearest_common(tokens, weights)
        if distance < ACCEPT:
            warnings.append(f'it sounds like the everyday word "{word}"')
    for other in avoid:
        other = str(other).strip()
        if other and other.lower() != name.strip().lower() and mutual_distance(name, other) / max(total, 1.0) < ACCEPT + MARGIN:
            warnings.append(f'it sounds close to "{other}"')
    if re.search(r"[cjqxyw]|g[ei]", name.lower()):
        warnings.append("its spelling can be read more than one way")
    return warnings


# ── Matching a transcript to an addressee ────────────────────────────────────
def match_addressee(transcript: str, names: Sequence[str], aliases: dict[str, Sequence[str]] | None = None) -> dict:
    """Decide which of ``names`` a transcript addresses.

    Returns ``status``: "match" (one agent), "group" (several, named in
    separate parts of the utterance), "ambiguous" (ask, don't guess),
    "broadcast" (everyone) or "none"; and ``addressed``, the names it chose.
    Every agent running this on the same transcript and roster agrees.
    """
    aliases = aliases or {}
    words = [(w, g2p(w)) for w in re.findall(r"[a-z']+", (transcript or "").lower())]
    texts = [w for w, _ in words]
    joined = " ".join(texts)
    broadcast = any(re.search(rf"\b{re.escape(p)}\b", joined) for p in BROADCAST_PHRASES)

    results = []
    for name in names:
        tokens, weights = sounds_of(name)
        if not tokens:
            continue
        total = sum(weights)
        best = (9.0, "", (-1, -1))
        for alias in aliases.get(name, ()):
            if alias and re.search(rf"\b{re.escape(alias.lower())}\b", joined):
                best = (0.0, alias.lower(), (-1, -1))
        for i in range(len(words)):
            heard: tuple[str, ...] = ()
            for j in range(i, min(i + 3, len(words))):
                heard = heard + words[j][1]
                if not heard:
                    continue
                d = weighted_distance(heard, tokens, weights) / total
                if d < best[0]:
                    best = (d, " ".join(texts[i: j + 1]), (i, j))
        results.append({"name": name, "distance": round(best[0], 3), "heard": best[1], "span": best[2]})
    results.sort(key=lambda r: r["distance"])

    def overlaps(a, b) -> bool:
        return a[0] < 0 or b[0] < 0 or not (a[1] < b[0] or b[1] < a[0])

    chosen: list[dict] = []
    unsure = False
    for r in results:
        if r["distance"] > ACCEPT:
            break
        rivals = [c for c in chosen if overlaps(c["span"], r["span"])]
        if rivals:
            if r["distance"] - rivals[0]["distance"] < MARGIN:
                unsure = True
            continue
        if chosen and r["distance"] > GROUP_ACCEPT:
            continue
        chosen.append(r)

    if unsure:
        status = "ambiguous"
    elif len(chosen) > 1:
        status = "group"
    elif chosen:
        status = "match"
    else:
        status = "broadcast" if broadcast else "none"
    for r in results:
        r.pop("span")
    return {
        "status": status,
        "addressed": [] if unsure else [c["name"] for c in chosen],
        "broadcast": broadcast,
        "candidates": [r for r in results if r["distance"] <= ACCEPT + MARGIN][:4],
    }
