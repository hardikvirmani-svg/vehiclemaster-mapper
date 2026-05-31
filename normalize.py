"""String normalization helpers used for fuzzy matching."""
import re

_SEPARATOR_RE = re.compile(r"[\(\)\[\]\{\}\-_/\\,.&+|]")
_MULTISPACE_RE = re.compile(r"\s+")


def normalize(value) -> str:
    """Lowercase, strip, and replace punctuation/separators with spaces."""
    if value is None:
        return ""
    s = str(value).lower().strip()
    if s in ("nan", "none", "null"):
        return ""
    s = _SEPARATOR_RE.sub(" ", s)
    s = _MULTISPACE_RE.sub(" ", s).strip()
    return s


def find_column(columns, keywords):
    """Return the first column whose normalized name contains every keyword.

    Used to auto-detect make/model/variant columns regardless of exact header text
    (e.g. matches both "make" and "Asset Make").
    """
    for col in columns:
        n = normalize(col)
        if all(k in n for k in keywords):
            return col
    return None
