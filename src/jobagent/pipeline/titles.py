from collections import deque
from collections.abc import Callable
from functools import lru_cache
import re
from unicodedata import combining, normalize


TitleMatcher = Callable[[str], bool]
_TOKEN = re.compile(r'"[^"\n]*"|[()]|[^\s()"]+|"')


def words(value: str) -> str:
    plain = value.casefold()
    if not plain.isascii():
        plain = "".join(char for char in normalize("NFKD", plain) if not combining(char))
    return " ".join(re.findall(r"[^\W_]+", plain))


def title_alternatives(query: str) -> list[tuple[str, ...]]:
    """Return the alternatives in a title query, keeping AND terms together."""
    tokens = deque(_TOKEN.findall(query))

    def atom() -> list[tuple[str, ...]]:
        token = tokens.popleft() if tokens else ""
        if token == "(":
            inner = expression()
            if not tokens or tokens.popleft() != ")":
                raise ValueError("Missing closing parenthesis in title query")
            return inner
        phrase = token[1:-1].strip() if token.startswith('"') and token.endswith('"') else ""
        if not words(phrase):
            raise ValueError("Expected a quoted phrase in title query")
        return [(phrase,)]

    def conjunction() -> list[tuple[str, ...]]:
        choices = atom()
        while tokens and tokens[0].upper() == "AND":
            tokens.popleft()
            right = atom()
            choices = [left + suffix for left in choices for suffix in right]
        return choices

    def expression() -> list[tuple[str, ...]]:
        choices = conjunction()
        while tokens and tokens[0].upper() == "OR":
            tokens.popleft()
            choices.extend(conjunction())
        return choices

    matches = expression()
    if tokens:
        raise ValueError(f"Unexpected token {tokens[0]!r} in title query")
    return matches


@lru_cache(maxsize=64)
def compile_query(query: str) -> TitleMatcher:
    choices = [tuple(f" {words(term)} " for term in group) for group in title_alternatives(query)]
    return lambda title: any(all(term in title for term in group) for group in choices)


def contains_denied_term(title: str, terms: tuple[str, ...]) -> bool:
    for term in terms:
        title_to_check = title
        if term == "staff":
            # The spec explicitly includes this common title at research labs.
            title_to_check = title.replace(" member of technical staff ", " ")
        if f" {term} " in title_to_check:
            return True
    return False
