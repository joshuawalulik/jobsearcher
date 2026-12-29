"""Word-boundary keyword matching shared by gates.py and score.py.

Profile keywords include awkward tokens: "ai" must not match "maintain",
"java" must not match "javascript", "rest" must not match "restaurant",
while ".net", "c++", and "ci/cd" contain regex metacharacters. A boundary
means "not adjacent to an alphanumeric", and is only enforced on a side
where the keyword itself starts/ends with an alphanumeric — so ".net"
still matches "ASP.NET" and "c++" matches "C++17"-free text without the
punctuation blocking the boundary check.

Whitespace in a keyword also matches hyphens, so "full stack" matches
"full-stack engineer".
"""

import re
from functools import lru_cache


@lru_cache(maxsize=1024)
def keyword_pattern(keyword: str) -> re.Pattern:
    """Compile a case-insensitive word-boundary pattern for one keyword."""
    body = r"[\s\-]+".join(re.escape(part) for part in keyword.split())
    prefix = r"(?<![A-Za-z0-9])" if keyword[:1].isalnum() else ""
    suffix = r"(?![A-Za-z0-9])" if keyword[-1:].isalnum() else ""
    return re.compile(f"{prefix}{body}{suffix}", re.IGNORECASE)


# The patterns above open with a lookbehind, so the regex engine has no
# literal to jump to and tries every character: about 0.2 ms per keyword on
# a long description, which across 57,000 postings was most of a rescore.
# A plain substring test on lowercased text answers "can't possibly match"
# a hundred times faster, and the pattern still decides every real match.
#
# Lowercasing must never hide a match the pattern would find. Ignoring case,
# an ASCII letter also matches these four characters, so they are mapped to
# that letter first (lower() alone turns the dotted capital I into two
# characters and leaves the other three as they are).
_CASE_EXTRAS = re.compile("[\u0130\u0131\u017f\u212a]")
_CASE_EXTRAS_MAP = str.maketrans(
    {"\u0130": "i", "\u0131": "i", "\u017f": "s", "\u212a": "k"}
)


@lru_cache(maxsize=8)
def _folded(text: str) -> str:
    if _CASE_EXTRAS.search(text):
        text = text.translate(_CASE_EXTRAS_MAP)
    return text.lower()


@lru_cache(maxsize=1024)
def _needle(keyword: str) -> str | None:
    """A lowercase substring any match of keyword must contain, or None.

    The longest whitespace-separated part: the pattern needs every part
    verbatim. Keywords with non-ASCII characters get no shortcut, since
    their case rules aren't covered by _folded.
    """
    parts = keyword.split()
    if not parts or not keyword.isascii():
        return None
    return max(parts, key=len).lower()


def contains_keyword(text: str, keyword: str) -> bool:
    needle = _needle(keyword)
    if needle is not None and needle not in _folded(text):
        return False
    return bool(keyword_pattern(keyword).search(text))


def matching_keywords(text: str, keywords: list[str]) -> list[str]:
    """Keywords found in text, in the order they appear in the profile."""
    return [kw for kw in keywords if contains_keyword(text, kw)]


# A sentence ends at a newline, a semicolon, or a full stop followed by
# whitespace, so the dots inside "Node.js" and ".NET" don't split one.
_SENTENCE_BREAK = re.compile(r"\.\s|[\n;]")


def only_in_keyword_lists(text: str, keyword: str, list_words: list[str], min_others: int) -> bool:
    """True when every mention of keyword sits in a pick-any list.

    A posting that says "one of Java, Python, Go or C++" isn't asking for
    C++. A mention counts as listed when its sentence also names at least
    min_others of list_words (the keyword itself never counts). One
    mention outside such a list makes the keyword a real hit.
    """
    pattern = keyword_pattern(keyword)
    others = [word for word in list_words if word.casefold() != keyword.casefold()]
    found = False
    for sentence in _SENTENCE_BREAK.split(text):
        if not pattern.search(sentence):
            continue
        found = True
        if sum(contains_keyword(sentence, word) for word in others) < min_others:
            return False
    return found


# "N+ years ... experience" with at most 60 chars between, not crossing a
# sentence boundary. Ranges ("2-4 years", "2 to 4 years") capture their
# lower bound; decimals ("1.5+ years") are read whole, with a lookbehind
# so the match can never start mid-number (the "5" of "1.5"). The
# lookahead keeps "experience" unconsumed so "2+ years ..., 10+ years ...
# experience" yields every number. The whitespace around the optional "+"
# is written so only one quantifier can take any run of spaces: two
# adjacent \s* made a digit followed by thousands of spaces take seconds
# (CodeQL py/polynomial-redos, Dec 15). Shared by the experience gate, the
# experience score penalty, and seniority detection.
_YEARS_PATTERN = re.compile(
    r"(?<![\d.])(\d{1,2}(?:\.\d{1,2})?)(?:\s*(?:[-–—]|to)\s*\d{1,2}(?:\.\d{1,2})?)?"
    r"\s*(?:\+\s*)?(?:years?|yrs?)"
    r"(?=[^.]{0,60}?experience)",
    re.IGNORECASE,
)

# A years phrase whose "experience" is followed by "with", "using", or
# "working with" is scoped to one technology ("3+ years of experience
# using AWS"), not the role's overall floor. Anchored at the years
# match's end, mirroring _YEARS_PATTERN's lookahead, so it classifies
# the same "experience" occurrence that validated the match.
_TECH_SCOPED_PATTERN = re.compile(
    r"^(?:(?!experience)[^.]){0,60}?experience\s+(?:working\s+)?(?:with|using)\b",
    re.IGNORECASE,
)

# Postings that never say "experience": "6+ years building and shipping web
# products", "Minimum 5 years of software development". Only consulted when
# _YEARS_PATTERN finds nothing, so it can't change a posting that already
# reads. Deliberately strict, because bare "N years" text is usually about
# something else (benefits vesting, "18 years of age", company history, a
# founder's bio): the number must look like a requirement ("N+", a range, or
# a minimum) and the words after it must be about engineering work.
_REQUIREMENT_NUMBER = (
    r"(?<![\d.])(?:"
    r"(\d{1,2}(?:\.\d{1,2})?)(?:\s*(?:[-–—]|to)\s*\d{1,2}(?:\.\d{1,2})?(?:\s*\+)?|\s*\+)"
    r"|(?<=minimum )(\d{1,2}(?:\.\d{1,2})?)"
    r"|(?<=minimum of )(\d{1,2}(?:\.\d{1,2})?)"
    r"|(?<=min )(\d{1,2}(?:\.\d{1,2})?)"
    r"|(?<=at least )(\d{1,2}(?:\.\d{1,2})?)"
    r")"
)
_ENGINEERING_WORK = (
    r"software|engineering|development|programming|coding|web|"
    r"back[- ]?end|front[- ]?end|full[- ]?stack"
)
_YEARS_OF_ENGINEERING_PATTERN = re.compile(
    _REQUIREMENT_NUMBER
    + r"\s*(?:years?|yrs?)['’]?\s+(?:"
    # "5+ years building", "5+ years of hands-on software development"
    r"(?:of\s+)?(?:(?:hands[- ]on|professional|production|commercial|industry)\s+)*"
    rf"(?:building|developing|shipping|writing|designing|{_ENGINEERING_WORK})\b"
    # "5+ years in software", "5+ years in a backend role"
    rf"|in\s+(?:an?\s+|the\s+)?(?:(?:professional|production|similar)\s+)*(?:{_ENGINEERING_WORK})\b"
    # "5+ years as a senior software engineer"
    r"|as\s+an?\s+(?:[\w/-]+\s+){0,3}?(?:engineer|developer|programmer)\b"
    # "5+ years working as a developer", "5+ years working in engineering"
    rf"|working\s+(?:as\s+an?\s+(?:[\w/-]+\s+){{0,3}}?(?:engineer|developer|programmer)\b"
    rf"|in\s+(?:an?\s+)?(?:{_ENGINEERING_WORK})\b)"
    r")",
    re.IGNORECASE,
)

# "5+ years building software, with at least 1-2 years on LLM apps": what
# follows "with" narrows the main bar, it doesn't replace it. Without this the
# lowest number would win and a five-year role would read as one. It only
# counts as narrowing when an earlier years figure sits in the same sentence:
# "a degree or equivalent, with 5+ years building software" IS the main bar.
_SUB_REQUIREMENT_LEAD = re.compile(
    r"\b(?:with|including|plus)\s+(?:(?:at\s+least|a\s+minimum\s+of|minimum(?:\s+of)?|min)\s+)?$",
    re.IGNORECASE,
)
_EARLIER_YEARS_IN_SENTENCE = re.compile(
    r"\d\s*(?:\+\s*)?(?:years?|yrs?)\b[^.\n]{0,100}$", re.IGNORECASE
)


# A years phrase under a "Preferred Qualifications" / "Nice to have" / "Bonus"
# heading is a wish, not the role's floor: "Required: 2+ years ... experience"
# followed by "Preferred: 1+ years of experience in backend services" is a
# two-year role, and reading it as one made it junior. A heading is a short
# line of its own (or the words before a colon at the start of a line); the
# section runs until the next short non-bullet line, which is taken as the
# next heading. Ending a section early only falls back to the old reading.
_PREFERRED_HEADING = re.compile(
    r"^[\s\W]{0,6}(?:preferred|nice[- ]to[- ]haves?|bonus|desired|pluses|"
    r"(?:a\s+)?plus\b|what(?:\s+would|['’]d)\s+be\s+nice|even\s+better)\b[^:.\n]{0,45}:?\s*$",
    re.IGNORECASE,
)
_PREFERRED_INLINE = re.compile(
    r"^[\s\W]{0,6}(?:preferred|nice[- ]to[- ]haves?|bonus|desired)\b[^:.\n]{0,45}:\s*\S",
    re.IGNORECASE,
)
_BULLET_LINE = re.compile(r"^\s*(?:[-*•·–]|\d{1,2}[.)])\s+")
_HEADING_MAX_CHARS = 70


def _preferred_spans(text: str) -> list[tuple[int, int]]:
    """Character ranges of the text that sit under a preferred-style heading."""
    spans: list[tuple[int, int]] = []
    open_at: int | None = None
    pos = 0
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        start, pos = pos, pos + len(line)
        if not stripped:
            continue
        if len(stripped) <= _HEADING_MAX_CHARS and _PREFERRED_HEADING.match(stripped):
            if open_at is None:
                open_at = start
            continue
        if _PREFERRED_INLINE.match(stripped):
            # "Preferred: 1+ years of ..." on one line covers that line only.
            if open_at is None:
                spans.append((start, pos))
            continue
        if (
            open_at is not None
            and len(stripped) <= _HEADING_MAX_CHARS
            and not _BULLET_LINE.match(line)
            and not stripped.endswith((".", ",", ";"))
        ):
            spans.append((open_at, start))
            open_at = None
    if open_at is not None:
        spans.append((open_at, len(text)))
    return spans


def _in_spans(spans: list[tuple[int, int]], index: int) -> bool:
    return any(start <= index < end for start, end in spans)


_SENTENCE = re.compile(r"[^.\n;!?]+")


def sentences_outside_preferred(text: str) -> list[str]:
    """The text's sentences and bullet lines, minus any that sit under
    a preferred-style heading: what a posting asks for, not what it
    would like."""
    spans = _preferred_spans(text)
    return [
        m.group(0).strip()
        for m in _SENTENCE.finditer(text)
        if m.group(0).strip() and not _in_spans(spans, m.start())
    ]


def _is_sub_requirement(text: str, start: int) -> bool:
    before = text[max(0, start - 130):start]
    return bool(
        _SUB_REQUIREMENT_LEAD.search(before) and _EARLIER_YEARS_IN_SENTENCE.search(before)
    )


_DIGIT = re.compile(r"\d")


def _matches_from_digits(pattern: re.Pattern, text: str):
    """pattern.finditer(text) for a pattern whose matches all start at a digit.

    Both years patterns open with lookbehinds, so finditer tries them at
    every character. Jumping from digit to digit gives the same matches in
    the same order (leftmost first, never overlapping) several times faster.
    """
    end = 0
    for digit in _DIGIT.finditer(text):
        start = digit.start()
        if start < end:
            continue
        match = pattern.match(text, start)
        if match:
            end = match.end()
            yield match


def _mentions_years(text: str) -> bool:
    """False when neither years pattern can match: no "year" or "yr" at all."""
    folded = _folded(text)
    return "year" in folded or "yr" in folded


def _years_of_engineering(text: str) -> list[float]:
    """Requirement-shaped engineering years, leaving out sub-requirements."""
    return [
        float(next(group for group in m.groups() if group))
        for m in _matches_from_digits(_YEARS_OF_ENGINEERING_PATTERN, text)
        if not _is_sub_requirement(text, m.start())
    ]


# One posting's years are read three times in a rescore (the experience
# gate, the score penalty, seniority); the small cache makes that once.
@lru_cache(maxsize=8)
def required_experience_years(text: str) -> int | float | None:
    """The lowest years-of-experience bar in the text, or None if absent.

    Postings listing several thresholds are nearly always tiered
    alternative qualifications ("Bachelor's AND 2+ years, OR Master's AND
    10+ years") where the lowest number is the real entry bar. Taking the
    minimum occasionally under-penalizes a posting with multiple genuine
    requirements by a few points; taking the maximum buried good jobs
    under tier language, which is the worse error.

    Technology-scoped phrases ("3+ years of experience using AWS") are
    excluded from the minimum when any general phrase exists: they bound
    one skill, not the role, and letting them win hid the real floor
    ("5+ years ... experience" postings scoring as 3-year roles). When
    every phrase is technology-scoped, the lowest still wins — a posting
    whose only stated bar is "5+ years of experience with React" means
    five years.

    Phrases under a preferred-style heading ("Preferred Qualifications",
    "Nice to have", "Bonus") never set the floor while a phrase exists
    outside one; a posting whose only years sit under such a heading still
    reads them.

    Postings that never say "experience" fall back to
    _YEARS_OF_ENGINEERING_PATTERN.

    Whole-number bars come back as int so stored reasons read "5 years",
    not "5.0 years"; fractional bars ("1.5+ years") stay float.
    """
    if not _mentions_years(text):
        return None
    years: list[float] = []
    general: list[float] = []
    preferred = _preferred_spans(text)
    wished: list[tuple[float, bool]] = []
    for m in _matches_from_digits(_YEARS_PATTERN, text):
        value = float(m.group(1))
        is_general = not _TECH_SCOPED_PATTERN.match(text[m.end():])
        if preferred and _in_spans(preferred, m.start()):
            wished.append((value, is_general))
            continue
        years.append(value)
        if is_general:
            general.append(value)
    if not years:
        # Every years phrase is a preferred one: it is the only bar stated.
        years = [value for value, _ in wished]
        general = [value for value, is_general in wished if is_general]
    if not years:
        # Fallback for postings that never use the word "experience".
        years = _years_of_engineering(text)
    if not years:
        return None
    lowest = min(general) if general else min(years)
    return int(lowest) if lowest.is_integer() else lowest
