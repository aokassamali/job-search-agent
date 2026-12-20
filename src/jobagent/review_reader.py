"""Format a private, navigable copy of the saved job without changing training text."""

import re

import discord

from jobagent.pipeline.descriptions import role_description
from jobagent.pipeline.review_sections import sections


def escape(text):
    return discord.utils.escape_markdown(discord.utils.escape_mentions(text), ignore_links=False)


def posting_preview(text):
    """Show the first lines of the work and qualifications, without ranking or interpreting them."""
    parts = list(sections(text))
    excerpts = []
    for kind, label, limit in (("duty", "Work", 425), ("required", "Qualifications", 350),
                               ("preferred", "Preferred", 175)):
        lines = [line for part in parts if part.kind == kind for line in part.lines]
        if lines:
            excerpt = escape(" ".join(lines))
            if len(excerpt) > limit:
                excerpt = excerpt[:limit - 1].rsplit(" ", 1)[0] + "…"
            excerpts.append(f"**{label}**\n{excerpt}")
    if excerpts:
        return "\n\n".join(excerpts)
    excerpt = escape(" ".join((role_description(text) or text).split()))
    return excerpt if len(excerpt) <= 650 else excerpt[:649] + "…"


def _paragraphs(line):
    # Keep short bullets intact. Give walls of prose paragraph breaks even if
    # the feed removed every newline and list marker.
    if len(line) <= 430:
        yield line
        return
    paragraph = ""
    for sentence in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9])", line):
        if paragraph and len(paragraph) + len(sentence) > 380:
            yield paragraph
            paragraph = ""
        paragraph = (paragraph + " " + sentence).strip()
    if paragraph:
        yield paragraph


def _size(text):
    return len(text.encode("utf-16-le")) // 2


def _chunks(text):
    while _size(text) > 3350:
        # Leave space for the heading, including when every character is an emoji.
        end = text.rfind(" ", 1200, 1650)
        if end < 0:
            end = 1650
        yield text[:end]
        text = text[end:].lstrip()
    yield text


def _paginate(blocks):
    """Break between bullets or paragraphs and repeat the heading on continuation pages."""
    pages, page = [], ""
    for _, header, lines, bullet in blocks:
        first = True
        for line in lines or [""]:
            for chunk in _chunks(line):
                prefix = ("\n\n" if first or not bullet else "\n") if page else ""
                part = prefix + (header if first else "") + chunk
                if page and _size(page) + _size(part) > 3800:
                    pages.append(page)
                    page = ""
                    part = header + chunk
                page += part
                first = False
    if page:
        pages.append(page)
    return pages


def posting_pages(text):
    """All pages in source order plus focused reading views for recognized sections."""
    blocks = []
    names = {"duty": "Work", "required": "Qualifications", "preferred": "Preferred"}
    for section in sections(text):
        header = f"**{escape(section.heading)}**\n" if section.heading else ""
        bullet = "• " if section.kind in names else ""
        lines = [bullet + escape(p) for line in section.lines for p in _paragraphs(line)]
        blocks.append((section.kind, header, lines, bullet))
    pages = _paginate(blocks) or ["No readable text was saved. Use **Can't judge** on the card."]
    tabs = {}
    for kind, name in names.items():
        selected = [block for block in blocks if block[0] == kind and block[2]]
        if selected and len(selected) != len(blocks):
            tabs[name] = _paginate(selected)
    return pages, tabs
