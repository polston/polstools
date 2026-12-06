"""Read and edit the owned Codex status line while preserving surrounding TOML."""

from dataclasses import dataclass
import json
import re
import tomllib


_STRING_OR_COMMENT = re.compile("""["'#]""")
_SCALAR_END = re.compile(r"[,}#\n]")


def _mask(text):
    """Hide quoted text and comment bodies without moving structural characters."""
    masked = list(text)
    pos = 0
    while match := _STRING_OR_COMMENT.search(text, pos):
        start = match.start()
        quote = text[start]
        if quote == "#":
            pos = text.find("\n", start)
            if pos < 0:
                pos = len(text)
            masked[start + 1:pos] = " " * (pos - start - 1)
            continue

        width = 3 if text.startswith(quote * 3, start) else 1
        pos = start + width
        while pos < len(text):
            if quote == '"' and text[pos] == "\\":
                pos += 2
            elif text.startswith(quote * width, pos):
                pos += width
                if width == 3:
                    # A fourth or fifth quote belongs to the multiline string.
                    for _ in range(2):
                        if text.startswith(quote, pos):
                            pos += 1
                break
            else:
                pos += 1
        masked[start:pos] = "@" * (pos - start)
    return "".join(masked)


def _key_path(key):
    # Delegate quoted segments, Unicode escapes and dotted keys to the TOML parser.
    node = tomllib.loads(key.strip() + " = 0")
    path = []
    while isinstance(node, dict):
        segment, node = next(iter(node.items()))
        path.append(segment)
    return tuple(path)


def _value_end(mask, start):
    if mask[start] in "[{":
        depth = 0
        for pos in range(start, len(mask)):
            if mask[pos] in "[{":
                depth += 1
            elif mask[pos] in "]}":
                depth -= 1
                if not depth:
                    return pos + 1
        raise ValueError("unterminated TOML value")
    match = _SCALAR_END.search(mask, start)
    end = match.start() if match else len(mask)
    return start + len(mask[start:end].rstrip())


@dataclass
class _Assignment:
    key: int
    start: int
    end: int


@dataclass
class _Layout:
    status: _Assignment | None = None
    header: int | None = None
    header_end: int | None = None
    section_end: int | None = None
    dotted: int | None = None
    inline: int | None = None


def _line_end(mask, pos):
    newline = mask.find("\n", pos)
    return len(mask) if newline < 0 else newline + 1


def _assignment(text, mask, pos):
    equals = mask.index("=", pos)
    path = _key_path(text[pos:equals])
    start = equals + 1
    while mask[start] in " \t":
        start += 1
    return path, _Assignment(pos, start, _value_end(mask, start))


def _inline_status(text, mask, start, end):
    pos = start + 1
    while pos < end - 1:
        if mask[pos] in " \t\r\n,":
            pos += 1
        elif mask[pos] == "#":
            pos = _line_end(mask, pos)
        else:
            path, assignment = _assignment(text, mask, pos)
            if path == ("status_line",):
                return assignment
            pos = assignment.end
    return None


def _layout(text):
    """Find editable spans in TOML already validated by read_codex_status."""
    mask = _mask(text)
    layout = _Layout()
    section = ()
    pos = 0
    while pos < len(mask):
        line = pos
        while pos < len(mask) and mask[pos] in " \t":
            pos += 1
        if pos == len(mask) or mask[pos] in "#\r\n":
            pos = _line_end(mask, pos)
        elif mask[pos] == "[":
            if section == ("tui",):
                layout.section_end = line
            width = 2 if mask.startswith("[[", pos) else 1
            close = mask.index("]", pos + width)
            section = _key_path(text[pos + width:close]) if width == 1 else None
            pos = _line_end(mask, close)
            if section == ("tui",):
                layout.header, layout.header_end, layout.section_end = line, pos, len(text)
        else:
            path, assignment = _assignment(text, mask, pos)
            if section == () and path[:1] == ("tui",):
                if path == ("tui",) and mask[assignment.start] == "{":
                    layout.inline = assignment.start
                    layout.status = _inline_status(text, mask, assignment.start, assignment.end)
                elif len(path) > 1:
                    layout.dotted = line
            if section is not None and section + path == ("tui", "status_line"):
                layout.status = assignment
            pos = _line_end(mask, assignment.end)
    return layout


def read_codex_status(text):
    tui = tomllib.loads(text).get("tui")
    if not isinstance(tui, dict) or "status_line" not in tui:
        return None
    value = tui["status_line"]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError("Codex tui.status_line must be a string array")
    return tuple(value)


def _check_comments(value):
    if "#" in _mask(value):
        raise ValueError("cannot replace Codex tui.status_line without losing array comments")


def set_codex_status(text, items):
    old_items = read_codex_status(text)
    layout = _layout(text)
    status = layout.status
    newline = "\r\n" if "\r\n" in text else "\n"
    value = json.dumps(list(items), ensure_ascii=False)
    previous = {
        "present": status is not None,
        "raw": None,
        "sectionPresent": any(pos is not None for pos in (layout.header, layout.inline, layout.dotted)),
    }
    if status:
        array = text[status.start:status.end]
        previous["raw"] = "status_line = " + array
        if old_items == tuple(items):
            return text, previous
        _check_comments(array)
        updated = text[:status.start] + value + text[status.end:]
    elif layout.inline is not None:
        pos = layout.inline + 1
        separator = ", " if tomllib.loads(text)["tui"] else ""
        updated = text[:pos] + "status_line = " + value + separator + text[pos:]
    else:
        literal = "status_line = " + value + newline
        if layout.dotted is not None:
            pos = layout.dotted
            literal = "tui." + literal
        elif layout.header_end is not None:
            pos = layout.header_end
        else:
            pos = len(text)
            literal = "[tui]" + newline + literal
        if pos and text[pos - 1] != "\n":
            literal = newline + literal
            previous["addedNewlineAt"] = pos
        updated = text[:pos] + literal + text[pos:]
    if read_codex_status(updated) != tuple(items):
        raise ValueError("written Codex tui.status_line failed verification")
    return updated, previous


def _remove_inline(text, status, opening):
    # Delete one separating comma. Leave comments and other members' trivia intact.
    mask = _mask(text)
    trivia = r"(?:\s|#[^\n]*(?:\n|$))*"
    after = re.match(trivia + r"(, ?)", mask[status.end:])
    if after:
        comma = status.end + after.start(1)
        return (text[:status.key] + text[status.end:comma]
                + text[status.end + after.end(1):])
    before = re.search(r",(" + trivia + r")\Z", mask[opening + 1:status.key])
    if before:
        comma = opening + 1 + before.start()
        return text[:comma] + text[comma + 1:status.key] + text[status.end:]
    return text[:status.key] + text[status.end:]


def restore_codex_status(text, previous):
    items = read_codex_status(text)
    layout = _layout(text)
    status = layout.status
    if not status:
        raise ValueError("Codex status line is missing during restore")
    array = text[status.start:status.end]
    if previous.get("present"):
        raw = previous.get("raw")
        if not isinstance(raw, str):
            raise ValueError("rollback metadata is missing the prior Codex setting")
        # Older journals store a full assignment, including indentation and comments.
        prior_text = "[tui]\n" + raw
        prior_items = read_codex_status(prior_text)
        prior = _layout(prior_text).status
        if not prior:
            raise ValueError("rollback metadata is missing the prior Codex setting")
        start = text.rfind("\n", 0, status.key) + 1
        end = _line_end(text, status.end)
        prior_end = _line_end(prior_text, prior.end)
        saved_array = prior_text[prior.start:prior.end]
        if (layout.header is not None and text[start:status.start] == "status_line = "
                and not text[status.end:end].strip() and prior_end == len(prior_text)
                and prior_text[len("[tui]\n"):prior.key].strip() == ""):
            # The managed assignment still owns the whole line. Keep its terminator.
            newline = "\r\n" if "\r\n" in text else "\n"
            replacement = raw.rstrip("\r\n").replace("\r\n", "\n").replace("\n", newline)
            if array != saved_array:
                _check_comments(array)
            restored = text[:start] + replacement + text[status.end:]
        elif prior_items == items:
            return text
        else:
            _check_comments(array)
            restored = text[:status.start] + saved_array + text[status.end:]
    else:
        _check_comments(array)
        if layout.inline is not None:
            restored = _remove_inline(text, status, layout.inline)
        else:
            start = text.rfind("\n", 0, status.key) + 1
            end = _line_end(text, status.end)
            suffix = text[status.end:end].lstrip(" \t")
            keep = text[start:status.key] + suffix if suffix.startswith("#") else ""
            if layout.header is not None and not previous.get("sectionPresent") and not keep:
                header = text[layout.header:layout.header_end].strip()
                body = text[layout.header_end:start] + text[end:layout.section_end]
                if header == "[tui]" and not body.strip():
                    start = layout.header
            added = previous.get("addedNewlineAt")
            if (isinstance(added, int) and not keep and end == len(text)
                    and 0 <= added < start and text[added:start] in ("\n", "\r\n")):
                start = added
            restored = text[:start] + keep + text[end:]
    tomllib.loads(restored)
    return restored
