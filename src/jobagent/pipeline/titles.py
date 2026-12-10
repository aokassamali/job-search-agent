from collections import deque
from collections.abc import Callable
import re
from unicodedata import combining, normalize


TitleMatcher = Callable[[str], bool]
_TOKEN = re.compile(r'"[^"\n]*"|[()]|[^\s()"]+|"')


def words(value: str) -> str:
    folded = normalize("NFKD", value.casefold())
    plain = "".join(char for char in folded if not combining(char))
    return " ".join(re.findall(r"[^\W_]+", plain))


def compile_query(query: str) -> TitleMatcher:
    """Compile quoted phrases with AND, OR, and parentheses."""
    tokens = deque(_TOKEN.findall(query))

    def atom() -> TitleMatcher:
        token = tokens.popleft() if tokens else ""
        if token == "(":
            inner = expression()
            if not tokens or tokens.popleft() != ")":
                raise ValueError("Missing closing parenthesis in title query")
            return inner
        phrase = words(token[1:-1]) if token.startswith('"') and token.endswith('"') else ""
        if not phrase:
            raise ValueError("Expected a quoted phrase in title query")
        return lambda title: f" {phrase} " in title

    def conjunction() -> TitleMatcher:
        terms = [atom()]
        while tokens and tokens[0].upper() == "AND":
            tokens.popleft()
            terms.append(atom())
        return lambda title: all(term(title) for term in terms)

    def expression() -> TitleMatcher:
        choices = [conjunction()]
        while tokens and tokens[0].upper() == "OR":
            tokens.popleft()
            choices.append(conjunction())
        return lambda title: any(choice(title) for choice in choices)

    matches = expression()
    if tokens:
        raise ValueError(f"Unexpected token {tokens[0]!r} in title query")
    return matches


def contains_denied_term(title: str, terms: tuple[str, ...]) -> bool:
    for term in terms:
        title_to_check = title
        if term == "staff":
            # The spec explicitly includes this common title at research labs.
            title_to_check = title.replace(" member of technical staff ", " ")
        if f" {term} " in title_to_check:
            return True
    return False
