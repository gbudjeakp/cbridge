"""Reads the project's C sources: which names they use, which headers they
include, and which C++ objects they declare with CBRIDGE(...)."""

import os
import re

C_EXTENSIONS = (".c", ".h")
_COMMENT_OR_STRING = re.compile(
    r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'', re.S)
_INCLUDE = re.compile(r'^[ \t]*#[ \t]*include[ \t]*[<"]([^>"]+)[>"]', re.M)
_IDENTIFIER = re.compile(r"[A-Za-z_]\w*")
_DECLARATION = re.compile(r"\b(CBRIDGE|CBRIDGE_EXPR)\s*\(")


def _strip(text, keep_strings):
    def replace(match):
        s = match.group(0)
        if s[0] == "/":
            return " " + "\n" * s.count("\n")
        return s if keep_strings else '""'
    return _COMMENT_OR_STRING.sub(replace, text)


def strip_code(text):
    """The text without comments and the contents of strings."""
    return _strip(text, keep_strings=False)


def strip_comments(text):
    return _strip(text, keep_strings=True)


def balanced(text, start):
    """text[start] is '('; return the index just past the matching ')'."""
    depth, i = 0, start
    while i < len(text):
        literal = _COMMENT_OR_STRING.match(text, i)
        if literal:
            i = literal.end()
            continue
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise ValueError("cbridge: unbalanced parentheses in: %s" % text[start:start + 60])


def split_args(text, limit=None, angles=False):
    """Split on top-level commas into at most limit pieces."""
    pieces, depth, start, i = [], 0, 0, 0
    while i < len(text):
        literal = _COMMENT_OR_STRING.match(text, i)
        if literal:
            i = literal.end()
            continue
        ch = text[i]
        if ch in "([{" or (angles and ch == "<"):
            depth += 1
        elif ch in ")]}" or (angles and ch == ">"):
            depth -= 1
        elif ch == "," and depth == 0 and (limit is None or len(pieces) < limit - 1):
            pieces.append(text[start:i].strip())
            start = i + 1
        i += 1
    pieces.append(text[start:].strip())
    return pieces


class Sources:
    """The C side of a project. texts: {path: file content}."""

    def __init__(self, texts):
        self.texts = texts
        self.words = set()
        self.includes = []
        self.objects = []      # (name, C++ type, constructor arguments, path)
        self.expressions = []  # (return type, name, parameters, C++ expression, path)
        for path, text in texts.items():
            self._scan(path, text)

    @classmethod
    def from_dirs(cls, dirs, exclude=()):
        texts = {}
        for top in dirs:
            for root, subdirs, files in os.walk(top):
                subdirs[:] = sorted(d for d in subdirs if not d.startswith(".") and
                                    os.path.join(root, d) not in exclude)
                for name in sorted(files):
                    if name.endswith(C_EXTENSIONS):
                        path = os.path.join(root, name)
                        with open(path, "r", encoding="utf-8", errors="replace") as f:
                            texts[path] = f.read()
        return cls(texts)

    def _scan(self, path, text):
        self.words.update(_IDENTIFIER.findall(_strip(text, keep_strings=False)))
        code = _strip(text, keep_strings=True)
        for header in _INCLUDE.findall(code):
            if header not in self.includes:
                self.includes.append(header)
        # directives may mention CBRIDGE (#ifdef, #define) without declaring anything
        code = re.sub(r"^[ \t]*#(?:\\\n|[^\n])*", "", code, flags=re.M)
        for match in _DECLARATION.finditer(code):
            end = balanced(code, match.end() - 1)
            body = code[match.end():end - 1]
            if match.group(1) == "CBRIDGE":
                head = split_args(body, 2, angles=True)
                if len(head) != 2:
                    raise ValueError("cbridge: expected CBRIDGE(Type, name, args...) in %s" % path)
                rest = split_args(head[1], 2)
                args = rest[1] if len(rest) > 1 else ""
                if rest[0] not in [o[0] for o in self.objects]:
                    self.objects.append((rest[0], head[0], args, path))
            else:
                parts = split_args(body, 4)
                if len(parts) != 4:
                    raise ValueError("cbridge: expected CBRIDGE_EXPR(type, name, (params), "
                                     "expression) in %s" % path)
                self.expressions.append(tuple(parts) + (path,))

    def candidates(self):
        """Every used word plus each prefix before an underscore (Serial_print -> Serial)."""
        out = set(self.words)
        for word in self.words:
            for i, ch in enumerate(word):
                if ch == "_" and i:
                    out.add(word[:i])
        return out
