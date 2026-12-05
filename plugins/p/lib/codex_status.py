"""Read and edit the owned Codex status line while preserving surrounding TOML."""

import json
import re
import tomllib


_SECTION_RE = re.compile(r"^\s*\[(\[[^\]]+\]|[^\]]+)\]\s*(?:#.*)?$")
_STATUS_RE = re.compile(r"""^\s*(?:status_line|"status_line"|'status_line')\s*=""")


_BASIC_ESCAPES = {
    '"': '"',
    "\\": "\\",
    "b": "\b",
    "t": "\t",
    "n": "\n",
    "f": "\f",
    "r": "\r",
}


def _skip_array_space(source, index, reject_comments=False):
    while index < len(source):
        if source[index] in " \t\r\n":
            index += 1
        elif source[index] == "#":
            if reject_comments:
                raise ValueError("cannot replace Codex tui.status_line without losing array comments")
            newline = source.find("\n", index)
            index = len(source) if newline < 0 else newline + 1
        else:
            break
    return index


def _parse_basic_string(source, index):
    if source.startswith('"""', index):
        raise ValueError("multiline strings are unsupported in Codex tui.status_line")
    index += 1
    value = []
    while index < len(source):
        char = source[index]
        if char == '"':
            return "".join(value), index + 1
        if char == "\\":
            index += 1
            if index >= len(source):
                break
            escape = source[index]
            if escape in _BASIC_ESCAPES:
                value.append(_BASIC_ESCAPES[escape])
                index += 1
                continue
            if escape in ("u", "U"):
                width = 4 if escape == "u" else 8
                digits = source[index + 1:index + 1 + width]
                if len(digits) != width or not re.fullmatch(r"[0-9A-Fa-f]+", digits):
                    raise ValueError("invalid Unicode escape in Codex tui.status_line")
                codepoint = int(digits, 16)
                if codepoint > 0x10FFFF or 0xD800 <= codepoint <= 0xDFFF:
                    raise ValueError("invalid Unicode escape in Codex tui.status_line")
                value.append(chr(codepoint))
                index += width + 1
                continue
            raise ValueError("invalid escape in Codex tui.status_line")
        if ord(char) < 0x20 and char != "\t":
            raise ValueError("control character in Codex tui.status_line")
        value.append(char)
        index += 1
    raise ValueError("unterminated string in Codex tui.status_line")


def _parse_literal_string(source, index):
    if source.startswith("'''", index):
        raise ValueError("multiline strings are unsupported in Codex tui.status_line")
    end = source.find("'", index + 1)
    if end < 0:
        raise ValueError("unterminated string in Codex tui.status_line")
    value = source[index + 1:end]
    if any(ord(char) < 0x20 and char != "\t" for char in value):
        raise ValueError("control character in Codex tui.status_line")
    return value, end + 1


def _parse_status_array(source, reject_comments=False):
    """Parse the TOML string-array subset accepted by Codex status_line."""
    index = _skip_array_space(source, 0)
    if index >= len(source) or source[index] != "[":
        raise ValueError("Codex tui.status_line must be a string array or null")
    start = index
    index = _skip_array_space(source, index + 1, reject_comments)
    values = []
    while index < len(source) and source[index] != "]":
        if source[index] == '"':
            value, index = _parse_basic_string(source, index)
        elif source[index] == "'":
            value, index = _parse_literal_string(source, index)
        else:
            raise ValueError("Codex tui.status_line must contain only strings")
        values.append(value)
        index = _skip_array_space(source, index, reject_comments)
        if index < len(source) and source[index] == ",":
            index = _skip_array_space(source, index + 1, reject_comments)
            continue
        if index >= len(source) or source[index] != "]":
            raise ValueError("invalid Codex tui.status_line string array")
    if index >= len(source):
        raise ValueError("unterminated Codex tui.status_line string array")
    end = index + 1
    if _skip_array_space(source, end) != len(source):
        raise ValueError("unexpected content after Codex tui.status_line")
    return tuple(values), start, end


def _validate_toml(text):
    if tomllib is not None and text.strip():
        tomllib.loads(text)


def _toml_lines(text):
    return text.splitlines(keepends=True)


def _newline(text):
    return "\r\n" if "\r\n" in text else "\n"


def _sections(lines):
    found = []
    for index, line in enumerate(lines):
        match = _SECTION_RE.match(line.rstrip("\r\n"))
        if match:
            found.append((match.group(1).strip(), index))
    return found


def _tui_bounds(lines):
    sections = _sections(lines)
    matches = [pos for pos, (name, _) in enumerate(sections) if name in ("tui", '"tui"', "'tui'")]
    if len(matches) > 1:
        raise ValueError("Codex config contains duplicate [tui] sections")
    if matches:
        pos = matches[0]
        start = sections[pos][1]
        end = sections[pos + 1][1] if pos + 1 < len(sections) else len(lines)
        return start, end
    return None


def _array_balance(fragment):
    balance = 0
    quote = None
    escaped = False
    for char in fragment:
        if quote:
            if escaped:
                escaped = False
            elif char == "\\" and quote == '"':
                escaped = True
            elif char == quote:
                quote = None
        elif char in ('"', "'"):
            quote = char
        elif char == "#":
            break
        elif char == "[":
            balance += 1
        elif char == "]":
            balance -= 1
    return balance


def _status_bounds(lines, section):
    if section is None:
        return None
    _, end = section
    start = section[0] + 1
    found = []
    for index in range(start, end):
        line = lines[index]
        if not _STATUS_RE.match(line):
            continue
        balance = _array_balance(line.split("=", 1)[1])
        stop = index + 1
        while balance > 0 and stop < end:
            balance += _array_balance(lines[stop])
            stop += 1
        found.append((index, stop))
    if len(found) > 1:
        raise ValueError("Codex config contains duplicate tui.status_line settings")
    return found[0] if found else None


def _assignment_parts(assignment):
    prefix, source = assignment.split("=", 1)
    values, start, end = _parse_status_array(source)
    return values, prefix + "=" + source[:start], source[start:end], source[end:]


def read_codex_status(text):
    _validate_toml(text)
    lines = _toml_lines(text)
    bounds = _status_bounds(lines, _tui_bounds(lines))
    return _assignment_parts("".join(lines[bounds[0]:bounds[1]]))[0] if bounds else None


def set_codex_status(text, items):
    _validate_toml(text)
    lines = _toml_lines(text)
    newline = _newline(text)
    section = _tui_bounds(lines)
    bounds = _status_bounds(lines, section)
    previous = {
        "present": bounds is not None,
        "raw": "".join(lines[bounds[0]:bounds[1]]) if bounds else None,
        "sectionPresent": section is not None,
    }
    value = "[" + ", ".join(json.dumps(item) for item in items) + "]"
    literal = "status_line = " + value + newline
    if bounds:
        old_items, prefix, array, suffix = _assignment_parts(previous["raw"])
        if old_items == tuple(items):
            value = array
        else:
            _parse_status_array(array, reject_comments=True)
        lines[bounds[0]:bounds[1]] = [prefix + value + suffix]
    elif section:
        insert_at = section[1]
        if insert_at > 0 and lines[insert_at - 1] and not lines[insert_at - 1].endswith(("\n", "\r")):
            lines[insert_at - 1] += newline
        lines.insert(insert_at, literal)
    else:
        if lines and lines[-1].strip():
            if not lines[-1].endswith(("\n", "\r")):
                lines[-1] += newline
            lines.append(newline)
        lines.extend(["[tui]" + newline, literal])
    updated = "".join(lines)
    tui = tomllib.loads(updated).get("tui")
    if not isinstance(tui, dict) or tui.get("status_line") != list(items):
        raise ValueError("written Codex tui.status_line failed verification")
    return updated, previous


def restore_codex_status(text, previous):
    lines = _toml_lines(text)
    section = _tui_bounds(lines)
    bounds = _status_bounds(lines, section)
    if not bounds:
        raise ValueError("Codex status line is missing during restore")
    items, prefix, array, suffix = _assignment_parts("".join(lines[bounds[0]:bounds[1]]))
    if previous.get("present"):
        raw = previous.get("raw")
        if not isinstance(raw, str):
            raise ValueError("rollback metadata is missing the prior Codex setting")
        prior_items, _, prior_array, _ = _assignment_parts(raw)
        if prior_items != items:
            _parse_status_array(array, reject_comments=True)
            lines[bounds[0]:bounds[1]] = [prefix + prior_array + suffix]
    else:
        _parse_status_array(array, reject_comments=True)
        indent = prefix[:len(prefix) - len(prefix.lstrip())]
        lines[bounds[0]:bounds[1]] = [indent + suffix.lstrip(" \t")] if "#" in suffix else []
        if not previous.get("sectionPresent"):
            section = _tui_bounds(lines)
            if section:
                body = lines[section[0] + 1:section[1]]
                header = lines[section[0]]
                if re.fullmatch(r"\s*\[\s*tui\s*\]\s*", header) and all(not line.strip() for line in body):
                    del lines[section[0]:section[1]]
    restored = "".join(lines)
    _validate_toml(restored)
    if previous.get("present"):
        read_codex_status(restored)
    return restored
