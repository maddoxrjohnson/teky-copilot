import unicodedata

from teky.domain.jobs import normalize_text

# Dropped from the end of a name before taking the surname.
_NAME_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv", "phd", "md", "mba", "cpa", "pe"})


# Part of the surname: "Ana de la Cruz" is a Delacruz, not a Cruz.
_PARTICLES = frozenset(
    {"de", "del", "della", "la", "le", "da", "das", "do", "dos", "di", "du", "van", "von", "der"}
    | {"den", "ter", "ten", "st", "bin", "al"}
)


def name_parts(full_name: str) -> tuple[str, str] | None:
    """The ASCII-folded first and last name, or None for a single word."""
    folded = unicodedata.normalize("NFKD", full_name)
    ascii_name = folded.encode("ascii", "ignore").decode().replace("'", "")
    # Word by word, so "Smith-Jones" stays one surname instead of becoming "jones".
    words = [w for w in (normalize_text(word).replace(" ", "") for word in ascii_name.split()) if w]
    while len(words) > 1 and words[-1] in _NAME_SUFFIXES:
        words.pop()
    words = [w for w in words if len(w) > 1 or w == words[0]]
    if len(words) < 2:
        return None
    last = words[-1]
    for word in reversed(words[1:-1]):
        if word not in _PARTICLES:
            break
        last = word + last
    return words[0], last


def contact_key(full_name: str) -> str:
    # Middle names and initials come and go between sources ("Jane A. Doe" vs "Jane Doe").
    parts = name_parts(full_name)
    return " ".join(parts) if parts else normalize_text(full_name) or full_name.strip().casefold()
