"""First step for a C file that uses C++ syntax: take out what has no place in C.

    class Blinker { ... };              moved to the C++ side, see Lowered.cpp
    void Blinker::update() { ... }      the same
    server.on("/", []() { ... });       a static function in front of the current one

The result is C apart from expressions and declarations, which cbridge_cxx.py handles.
Line numbers are kept, with #line where code moves.
"""

import re

TOKEN = re.compile(r"""
    (?P<skip>  //(?:\\\n|[^\n])* | /\*.*?\*/ | \s+ | \\\n
             | ^[ \t]*\#[ \t]*include[^\n]* )
  | (?P<text>  "(?:\\.|[^"\\\n])*" | '(?:\\.|[^'\\\n])*' )
  | (?P<number> \.?\d(?:[eEpP][+-]|[\w.])* )
  | (?P<word>  [A-Za-z_]\w* )
  | (?P<op>    -> | :: | \.\.\. | [=!<>+\-*/%&|^]= | && | \|\| | \+\+ | -- | . )
""", re.S | re.M | re.X)
DIRECTIVE = re.compile(r"^[ \t]*#(?:\\\n|[^\n])*", re.M)
OPEN, CLOSE = {"(": ")", "[": "]", "{": "}"}, {")", "]", "}"}
_NUMBERS = ["bool", "char", "byte", "uint8_t", "int", "unsigned int", "long", "unsigned long",
            "float", "double"]  # in the order C converts them
_SIMPLE = {"constexpr": "const", "nullptr": "NULL"}


class Lowered:
    """text: the C file; cpp: [(line, C++ code)]; problems: [(line, message)]."""

    def __init__(self, text):
        self.cpp, self.problems, self.lambdas = [], [], 0
        self.text = self._simple_words(text)
        self._move_classes()
        while self._move_lambda():
            pass

    def _scan(self):
        """Tokens (text, start, end) outside directives, and the matching brackets."""
        blank = DIRECTIVE.sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), self.text)
        self.tokens = [(m.group(0), m.start(), m.end()) for m in TOKEN.finditer(blank)
                       if m.lastgroup != "skip"]
        self.partner, stack = {}, []
        for i, (token, _, _) in enumerate(self.tokens):
            if token in OPEN:
                stack.append(i)
            elif token in CLOSE and stack and OPEN[self.tokens[stack[-1]][0]] == token:
                self.partner[stack[-1]] = i
                self.partner[i] = stack.pop()

    def _at(self, i):
        return self.tokens[i][0] if 0 <= i < len(self.tokens) else ""

    def _line(self, offset):
        """The line in the original file, which #line may have changed."""
        return line_of(self.text, offset)

    def _simple_words(self, text):
        out, last = [], 0
        for m in TOKEN.finditer(text):
            if m.lastgroup == "word" and m.group(0) in _SIMPLE:
                out += [text[last:m.start()], _SIMPLE[m.group(0)]]
                last = m.end()
        return "".join(out) + text[last:]

    # -- file scope ---------------------------------------------------------
    def _items(self):
        """(first token, token after the last) of every declaration at file scope."""
        i = start = 0
        while i < len(self.tokens):
            token = self._at(i)
            if token == "{" and self._at(i - 1) == '"C"':
                start = i = i + 1
                continue
            if token == "}":  # the end of extern "C" {
                start = i = i + 1
                continue
            if token in OPEN and i in self.partner:
                i = self.partner[i]
                if token == "{" and not self._needs_semicolon(start, i):
                    yield start, i + 1
                    start = i + 1
            elif token == ";":
                yield start, i + 1
                start = i + 1
            i += 1

    def _needs_semicolon(self, start, close):
        """Does the declaration go on after this '}'?"""
        words = [self._at(i) for i in self._outside(start, close)]
        if "(" in words and "=" not in words and words[0] != "typedef":
            return self._at(close + 1) in (",", "{")  # : a{1}, b{2} {
        return words[0] not in ("namespace", "extern") or "=" in words

    def _outside(self, i, end):
        """Tokens not inside brackets; the opening brackets are included."""
        while i < end:
            yield i
            i = self.partner.get(i, i) + 1 if self._at(i) in OPEN else i + 1

    def _is_cpp(self, start, end):
        first, second = self._at(start), self._at(start + 1)
        if first in ("class", "template", "namespace", "using"):
            return True
        if first == "enum":
            return second in ("class", "struct")
        outside = list(self._outside(start, end))
        if first in ("struct", "union"):
            body = next((i for i in outside if self._at(i) == "{"), None)
            if body is not None and "(" not in [self._at(i) for i in outside if i < body]:
                return ":" in [self._at(i) for i in outside if i < body] or \
                    self._has_cpp_members(body)
        # Type Class::member(...) { } or Type Class::member = value;
        for i in outside:
            if self._at(i) in ("=", "(", "{"):
                return False
            if self._at(i) == "::":
                name = i + 1 + (self._at(i + 1) == "~")
                if self._at(name + 1) == "::":
                    continue
                special = self._at(name) == self._at(i - 1)
                before = i - 1
                while self._at(before - 1) == "::":
                    before -= 2
                return self._at(name) == "operator" or (special or before > start) and \
                    self._at(name + 1) in ("(", "=", ";", "[")
        return False

    def _has_cpp_members(self, body):
        inside = list(self._outside(body + 1, self.partner.get(body, body)))
        for i in inside:
            token = self._at(i)
            if token in ("public", "private", "protected", "static", "virtual", "String", "=") or \
                    token == "(" and self._at(i + 1) not in ("*", "(") and \
                    re.match(r"\w", self._at(i - 1)):
                return True
        return False

    def _move_classes(self):
        self._scan()
        out, last = [], 0
        for start, end in self._items():
            if start < end and self._is_cpp(start, end):
                begin, stop = self.tokens[start][1], self.tokens[end - 1][2]
                self.cpp.append((self._line(begin), self.text[begin:stop]))
                out += [self.text[last:begin], "\n" * self.text.count("\n", begin, stop)]
                last = stop
        self.text = "".join(out) + self.text[last:]

    # -- lambdas ------------------------------------------------------------
    def _move_lambda(self):
        """Turn the last lambda (so an inner one first) into a function."""
        self._scan()
        for i in range(len(self.tokens) - 1, -1, -1):
            parts = self._lambda(i)
            if parts:
                break
        else:
            return False
        parameters, result, body = parts
        begin, stop = self.tokens[i][1], self.tokens[self.partner[body]][2]
        line = self._line(begin)
        captured = [self._at(j) for j in range(i + 1, self.partner[i])
                    if re.match(r"\w", self._at(j)) and self._at(j) != "this"]
        if captured:
            self.problems.append((line, "a lambda in C cannot capture '%s', make it a global "
                                        "variable" % captured[0]))
        code = self.text[self.tokens[body][1]:stop]
        if result is None:
            result = self._result(body, line, parameters)
        name = "cbridge_lambda_%d" % self.lambdas
        self.lambdas += 1
        function = "\n#line %d\nstatic %s %s(%s)\n#line %d\n%s" % (
            line, result, name, " ".join(parameters.split()) or "void",
            self._line(self.tokens[body][1]), code)
        item = next(start for start, end in self._items() if start <= i < end)
        top = self.tokens[item][1]
        # whatever follows moves down, so say which line it is
        after = "\n#line %d\n%s" % (self._line(top), " " * (top - self.text.rfind("\n", 0, top) - 1))
        self.text = "".join((self.text[:top], function, after, self.text[top:begin], name,
                             "\n" * self.text.count("\n", begin, stop), self.text[stop:]))
        return True

    def _lambda(self, i):
        """(parameters, result or None, token of the body) if a lambda starts at token i."""
        if self._at(i) != "[" or i not in self.partner or \
                re.match(r"[\w\])]", self._at(i - 1)) and self._at(i - 1) != "return":
            return None
        j, parameters, result = self.partner[i] + 1, "", None
        if self._at(j) == "(" and j in self.partner:
            parameters = self.text[self.tokens[j][2]:self.tokens[self.partner[j]][1]]
            j = self.partner[j] + 1
        elif self._at(j) != "{":
            return None
        if self._at(j) == "mutable":
            j += 1
        if self._at(j) == "->":
            start = j + 1
            while j < len(self.tokens) and self._at(j) not in ("{", ";"):
                j += 1
            result = self.text[self.tokens[start][1]:self.tokens[j - 1][2]] if j > start else None
        return (parameters, result, j) if self._at(j) == "{" and j in self.partner else None

    def _result(self, body, line, parameters):
        """The return type of a lambda that does not say it."""
        for i in range(body, self.partner[body]):
            if self._at(i) == "return" and self._at(i + 1) != ";":
                words = []
                while self._at(i + 1) not in (";", ""):
                    i += 1
                    words.append(self._at(i))
                if {"<", ">", "==", "!=", "<=", ">=", "&&", "||", "!", "true", "false"} & set(words) \
                        and "?" not in words:
                    return "bool"
                types = {m.group(2): m.group(1) for m in (
                    re.match(r"\s*(?:const )?([\w ]+?)\s+&?(\w+)\s*$", p)
                    for p in parameters.split(",")) if m}
                used = [types.get(w, "") for w in words if re.match(r"[A-Za-z_]", w)]
                if all(t in _NUMBERS for t in used) and not any(w[0] in "\"'" for w in words):
                    used += ["double" if re.match(r"\d*\.", w) else "int" for w in words
                             if re.match(r"\.?\d", w)]
                    return max(used, key=_NUMBERS.index) if used else "int"
                self.problems.append((line, "say what this lambda returns, for example "
                                            "[](int a) -> int { ... }"))
                return "int"
        return "void"


def line_of(text, offset):
    marks = list(re.finditer(r"^#line (\d+)[^\n]*\n", text[:offset], re.M))
    if marks:
        return int(marks[-1].group(1)) + text.count("\n", marks[-1].end(), offset)
    return text.count("\n", 0, offset) + 1
