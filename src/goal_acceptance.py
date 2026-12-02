"""Recognize acceptance criteria that a user explicitly supplies as a list."""

import re
from collections.abc import Iterator


_LABEL = r"(?:acceptance criteria|验收条件|验收标准|验收项)"
_HEADING = re.compile(
    r"^ {0,3}(?:#{1,6}[ \t]+)?"
    rf"(?:(?P<bold>\*\*|__){_LABEL}\s*(?:[:：]\s*(?P=bold)|(?P=bold)\s*[:：]?)|{_LABEL}\s*[:：]?)"
    r"(?:[ \t]+#+)?[ \t]*$",
    re.IGNORECASE,
)
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_ITEM = re.compile(
    r"^ {0,3}(?:(?:[-*+•]|[0-9０-９]+[.)])[ \t]+|[0-9０-９]+[、．）][ \t]*)(.+)$"
)
_CHECKBOX = re.compile(r"^\[[ xX]\](?:[ \t]+|$)")


def unquoted_instruction_lines(request: str) -> Iterator[str | None]:
    """Yield physical lines, marking fenced, quoted and indented examples as boundaries."""
    fence = ""
    for line in request.splitlines():
        marker = _FENCE.match(line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
            yield None
        elif marker:
            fence = marker[1]
            yield None
        elif line.startswith(("    ", "\t")) or line.lstrip(" ").startswith(">"):
            yield None
        else:
            yield line


def explicit_acceptance(request: str) -> list[str] | None:
    """Return the first labelled list in order, or None for an unlabelled request."""
    criteria = None
    collecting = False
    for line in unquoted_instruction_lines(request):
        if line is None:
            collecting = False
            continue
        if _HEADING.fullmatch(line):
            if criteria is not None:
                raise ValueError("Provide one labelled acceptance list.")
            criteria, collecting = [], True
            continue
        if not collecting or not line.strip():
            continue
        item = _ITEM.match(line)
        if not item:
            collecting = False
            continue
        label = _CHECKBOX.sub("", item[1].strip()).strip()
        if not label or len(label) > 500:
            raise ValueError("Each acceptance label must contain one to 500 characters.")
        if label not in criteria:
            criteria.append(label)
            if len(criteria) > 20:
                raise ValueError("Provide at most 20 distinct acceptance labels.")
    if criteria == []:
        raise ValueError("Add at least one list entry under the acceptance heading.")
    return criteria
