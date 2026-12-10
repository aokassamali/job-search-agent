from dataclasses import dataclass
import json
from pathlib import Path
import re


@dataclass(frozen=True)
class Board:
    name: str
    ats: str
    slug: str

    @property
    def key(self) -> str:
        return f"{self.ats}/{self.slug}"


def nightly_board_limit(config_path: Path) -> int | None:
    settings = json.loads(config_path.read_text(encoding="utf-8")).get("employer_boards", {})
    if not isinstance(settings, dict):
        raise ValueError("Set employer_boards to an object.")
    limit = settings.get("per_night")
    if limit is not None and (type(limit) is not int or limit < 1):
        raise ValueError("Set employer_boards.per_night to a positive integer or null.")
    return limit


def load_boards(path: Path) -> list[Board]:
    config = json.loads(path.read_text(encoding="utf-8"))
    companies = config.get("companies") if isinstance(config, dict) else None
    if not isinstance(companies, list) or not companies:
        raise ValueError(f"{path} must contain a nonempty companies list.")

    boards = []
    seen = set()
    for number, company in enumerate(companies, start=1):
        if not isinstance(company, dict):
            raise ValueError(f"Company {number} in {path} must be an object.")
        name, ats, slug = (company.get(key) for key in ("name", "ats", "board"))
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"Company {number} in {path} must have a name.")
        if ats not in ("greenhouse", "lever", "ashby"):
            raise ValueError(f"{name} must use the greenhouse, lever, or ashby ATS.")
        if not isinstance(slug, str) or not re.fullmatch(r"[\w-]+", slug, flags=re.ASCII):
            raise ValueError(f"{name} must have a valid board slug.")
        if (ats, slug) in seen:
            raise ValueError(f"Board {slug} appears more than once for {ats}.")
        seen.add((ats, slug))
        boards.append(Board(name.strip(), ats, slug))
    return boards
