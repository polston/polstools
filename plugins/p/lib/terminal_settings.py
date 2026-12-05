"""Edit Windows Terminal action arrays without reserializing settings JSONC."""

from dataclasses import dataclass
import json
import re


@dataclass
class Node:
    value: object
    start: int
    end: int
    children: object = None
    key_starts: dict | None = None


class Parser:
    space = re.compile(r"(?:\s+|//[^\r\n]*|/\*[\s\S]*?\*/)*")

    def __init__(self, text):
        self.text = text
        self.pos = 0
        self.decoder = json.JSONDecoder(parse_constant=self.invalid_constant)

    @staticmethod
    def invalid_constant(value):
        raise ValueError("invalid Terminal JSONC number: " + value)

    def token(self):
        self.pos = self.space.match(self.text, self.pos).end()
        return self.text[self.pos:self.pos + 1]

    def consume(self, token):
        if self.token() != token:
            raise ValueError("invalid Terminal JSONC")
        self.pos += 1

    def node(self, depth=0):
        if depth > 64:
            raise ValueError("Terminal settings exceed nesting limit")
        ch = self.token()
        start = self.pos
        if ch not in ("[", "{"):
            value, self.pos = self.decoder.raw_decode(self.text, self.pos)
            return Node(value, start, self.pos)
        self.pos += 1
        obj = ch == "{"
        close = "}" if obj else "]"
        children = {} if obj else []
        key_starts = {} if obj else None
        while self.token() != close:
            if obj:
                key_node = self.node(depth + 1)
                key = key_node.value
                if not isinstance(key, str) or key in children:
                    raise ValueError("ambiguous Terminal object key")
                key_starts[key] = key_node.start
                self.consume(":")
                children[key] = self.node(depth + 1)
            else:
                children.append(self.node(depth + 1))
            if self.token() == close:
                break
            self.consume(",")
        self.consume(close)
        value = ({key: child.value for key, child in children.items()} if obj
                 else [child.value for child in children])
        return Node(value, start, self.pos, children, key_starts)


def document(text):
    parser = Parser(text)
    root = parser.node()
    if parser.token() or not isinstance(root.value, dict):
        raise ValueError("invalid Terminal settings document")
    return root


ACTION_ID = "User.polstools.shiftEnter"
ACTION = {"id": ACTION_ID, "command": {"action": "sendInput", "input": "\n"}}
BINDING = {"keys": "shift+enter", "id": ACTION_ID}


def shifted(keys):
    if isinstance(keys, list):
        return any(shifted(key) for key in keys)
    return isinstance(keys, str) and set(keys.lower().split("+")) == {"shift", "enter"}


def collection(root, name):
    node = root.children.get(name)
    if node and (not isinstance(node.value, list)
                 or any(not isinstance(item, dict) for item in node.value)):
        raise ValueError("invalid Terminal " + name)
    return node.value if node else []


def inspect(text):
    root = document(text)
    actions = collection(root, "actions")
    bindings = collection(root, "keybindings")
    by_id = {}
    for item in actions:
        if "id" in item:
            key = item["id"]
            if not isinstance(key, str) or key in by_id:
                raise ValueError("ambiguous Terminal action ID")
            by_id[key] = item.get("command")
    found = [item for item in actions + bindings if shifted(item.get("keys"))]
    if len(found) > 1:
        raise ValueError("ambiguous Shift+Enter binding")
    if found:
        item = found[0]
        command = item.get("command", by_id.get(item.get("id")))
        if command != ACTION["command"]:
            raise ValueError("Shift+Enter is already assigned")
        return root, True, False
    if ACTION_ID in by_id and by_id[ACTION_ID] != ACTION["command"]:
        raise ValueError("Terminal action ID is already assigned")
    if ACTION_ID not in by_id and any(b.get("id") == ACTION_ID for b in bindings):
        raise ValueError("unresolved Terminal action reference")
    return root, False, ACTION_ID not in by_id


def add(text, name, value):
    root = document(text)
    node = root.children.get(name)
    encoded = json.dumps(value, ensure_ascii=False)
    if node is None:
        return insert(text, root, json.dumps(name) + ": [" + encoded + "]")
    return insert(text, node, encoded)


def insert(text, node, encoded):
    pos = node.start + 1
    return text[:pos] + encoded + (", " if node.children else "") + text[pos:]


def apply(text):
    root, exists, needs_action = inspect(text)
    if exists:
        return text, {}
    if needs_action:
        text = add(text, "actions", ACTION)
    result = add(text, "keybindings", BINDING)
    if not inspect(result)[1]:
        raise ValueError("Terminal edit failed verification")
    return result, {"action": needs_action, "created": [
        key for key in ("actions", "keybindings") if key not in root.children
    ]}


def remove_span(text, start, end, previous_end):
    parser = Parser(text)
    parser.pos = end
    edits = [(start, end)]
    if parser.token() == ",":
        edits.append((parser.pos, parser.pos + 1))
    elif previous_end is not None:
        parser.pos = previous_end
        parser.consume(",")
        edits.append((parser.pos - 1, parser.pos))
    for first, last in sorted(edits, reverse=True):
        text = text[:first] + text[last:]
    return text


def remove_item(text, name, expected):
    array = document(text).children.get(name)
    matches = [i for i, node in enumerate(array.children) if node.value == expected] if array else []
    if len(matches) != 1:
        raise ValueError("owned Terminal item changed")
    index = matches[0]
    node = array.children[index]
    if "//" in text[node.start:node.end] or "/*" in text[node.start:node.end]:
        raise ValueError("owned Terminal item contains an added comment")
    return remove_span(text, node.start, node.end, array.children[index - 1].end if index else None)


def remove_empty_field(text, name):
    root = document(text)
    node = root.children.get(name)
    if not node or node.value != []:
        return text
    start = root.key_starts[name]
    if "//" in text[start:node.end] or "/*" in text[start:node.end]:
        return text
    names = list(root.children)
    index = names.index(name)
    previous = root.children[names[index - 1]].end if index else None
    return remove_span(text, start, node.end, previous)


def restore(text, previous):
    root, bound, _ = inspect(text)
    if not bound:
        raise ValueError("owned Terminal binding changed")
    bindings = [item for item in collection(root, "keybindings") if shifted(item.get("keys"))]
    if len(bindings) != 1 or bindings[0].get("id") != ACTION_ID or set(bindings[0]) != {"keys", "id"}:
        raise ValueError("owned Terminal binding changed")
    binding = bindings[0]
    keys = binding["keys"] if isinstance(binding["keys"], list) else [binding["keys"]]
    if len(keys) != 1 or not shifted(keys[0]):
        raise ValueError("owned Terminal binding has additional keys")
    result = remove_item(text, "keybindings", binding)
    if previous["action"]:
        remaining = collection(document(result), "keybindings")
        if not any(item.get("id") == ACTION_ID for item in remaining):
            result = remove_item(result, "actions", ACTION)
    for name in previous.get("created", []):
        result = remove_empty_field(result, name)
    document(result)
    return result
