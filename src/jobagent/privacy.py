"""Remove phone fields and incidental numbers from contact records only."""

import re

PHONE = re.compile(
    r"(?<!\w)(?:\+?1[ .-]?)?\(?\d{3}\)?[ .-]?\d{3}[ .-]?\d{4}(?!\w)"
    r"|\+\d(?:[ ().-]*\d){7,14}(?!\d)"
    r"|\b(?:phone|mobile|tel|fax|call)\b[ :.+()-]*\d(?:[ ().-]*\d){6,14}", re.I)


# Consume web links before testing free text. Profile slugs and requisition
# paths often contain long numbers, including in the middle of an excerpt.
_CONTACT_TEXT = re.compile(r"https?://\S+|(?P<number>" + PHONE.pattern + ")", re.I)


def contact_data(value):
    """Discard unsolicited fields before caching a people search, even within nested records."""
    if isinstance(value, dict):
        return {k: contact_data(v) for k, v in value.items()
                if not re.search(r"phone|mobile|fax|telephone|direct.?dial|^tel$", k, re.I)}
    if isinstance(value, list):
        return [contact_data(x) for x in value]
    if isinstance(value, str) and PHONE.search(value):
        cleaned = _CONTACT_TEXT.sub(lambda m: "" if m["number"] else m[0], value)
        return cleaned.strip() if cleaned != value else value
    return value
