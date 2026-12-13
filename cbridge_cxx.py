"""C++ object syntax in C files, translated to calls of the generated C functions.

    DHT dht(2, DHT11);            defined on the C++ side
    dht.begin();                  dht_begin();
    DateTime now = rtc.now();     a local object, copied and destroyed like in C++
    now.year()                    DateTime_year(&now)

Anything on objects that C has no syntax for ("a" + s, x[i], out << y, f<int>(z)) becomes
a call of a function running that expression in C++, with the variables it uses passed in.

This works on tokens and knows the classes from the C++ headers, but it is not a C++
compiler: it follows expressions that start at a variable, class or function it knows
and leaves everything else exactly as it was. Line numbers never change.
"""

import re
from collections import Counter, OrderedDict

from cbridge_lower import CLOSE as _CLOSE, DIRECTIVE as _DIRECTIVE, OPEN as _OPEN, \
    TOKEN as _TOKEN, line_of

_BUILTIN = {"void", "char", "short", "int", "long", "float", "double", "signed", "unsigned",
            "bool", "_Bool"}
_SCOPED = re.compile(r"\b[A-Za-z_]\w*(?:::[A-Za-z_]\w*)+")
_TYPE_WORDS = _BUILTIN | {"const", "volatile", "struct", "union", "enum"}
_CASTS = {"static_cast", "reinterpret_cast", "const_cast"}
_KEYWORDS = {"if", "for", "while", "do", "switch", "case", "default", "return", "goto", "break",
             "continue", "else", "typedef", "extern", "static", "sizeof"}
# Operators C does not have for objects.
_OPERATORS = {"+", "-", "*", "/", "%", "<", ">", "<=", ">=", "==", "!=", "+=", "-=", "*=", "/=",
              "%=", "&=", "|=", "^=", "&", "|", "^", "++", "--", "[", "(", "?", ":"}
_SEPARATORS = {"&&", "||", "?", ":"}
_CLEANUP = "__attribute__((cleanup(%s)))"


class Value:
    """What an expression denotes: an object of class cls behind 'pointers' levels.

    name: set for objects with functions of their own (dht -> dht_begin).
    address: C expression for the object's address, if it is not just '&' + text.
    text: the expression is a String the C side sees as const char *.
    """

    def __init__(self, cls, pointers=0, name=None, address=None, text=False):
        self.cls, self.pointers, self.name = cls, pointers, name
        self.address, self.text = address, text


class Member:
    """A generated C function. result: Value or None; dereference: C++ returns an object
    or reference where the C function returns a pointer; setter: function assigning a field;
    parameter(i): ({classes}, True if C++ takes a reference) for argument i;
    temporary: the result is overwritten by the next call; counts: accepted numbers of
    arguments, if known.
    """

    def __init__(self, function, result=None, dereference=False, setter=None,
                 parameter=lambda i, count: (set(), False), temporary=False, counts=None):
        self.function, self.result, self.dereference = function, result, dereference
        self.setter, self.parameter, self.temporary = setter, parameter, temporary
        self.counts = counts


class Declared:
    """A variable or parameter. at, end: tokens where its scope starts and stops;
    value: as an object, or None; type: its C++ type, or None if unknown;
    reference: C has a pointer where C++ has a reference."""

    def __init__(self, at, end, value, type_, reference=False):
        self.at, self.end, self.value, self.type = at, end, value, type_
        self.reference = reference


class Parameter:
    """type: C++ type without const and &; name: its token, or None; default: C++ text."""

    def __init__(self, type_, cls, pointers, reference, const, name, default):
        self.type, self.cls, self.pointers = type_, cls, pointers
        self.reference, self.const, self.name, self.default = reference, const, name, default


class Function:
    """A function of the C files. result: like a Parameter; params: None if it has
    parameters that are not understood, such as function pointers."""

    def __init__(self, name, result, params, static):
        self.name, self.result, self.params, self.static = name, result, params, static
        self.key = None if params is None else tuple(
            p.type + "&" * p.reference for p in params)

    def needed(self):
        return len([p for p in self.params if p.default is None])


class Translator:
    """classes supplies the C++ knowledge, see Bridge in cbridge_core.py."""

    def __init__(self, classes, path):
        self.classes, self.path = classes, path
        self.label = re.split(r"[\\/]", path)[-1]  # for messages
        self.calls, self.missing, self.repeated = {}, False, False

    def prepare(self, text):
        """Split into tokens and read the function signatures."""
        self.scoped, self.slots, self.pending = {}, OrderedDict(), None
        self.declared, self.replace, self.prologue, self.auto = {}, {}, {}, {}
        self.peeking, self.target, self.hard, self.appended = False, None, {}, {}
        text = self._join_templates(self._join_scopes(text))
        self.text, self.tokens = text, []
        directives = [m.span() for m in _DIRECTIVE.finditer(text)]
        self.directive = []  # for each token: the directive it is in, or None
        for match in _TOKEN.finditer(text):
            while directives and directives[0][1] <= match.start():
                directives.pop(0)
            if match.lastgroup != "skip":
                self.tokens.append((match.group(0), match.start(), match.end(), match.lastgroup))
                inside = directives and directives[0][0] <= match.start()
                self.directive.append(directives[0] if inside else None)
        self._match_brackets()
        self.functions = []  # (Function, name token, body token or None)
        self._signatures()
        return self

    def translate(self):
        count, text = len(self.tokens), self.text
        if not count:
            return text
        for function, name, body in self.functions:
            self._rewrite_signature(function, name, body)
        self._declarations()
        self.hard = {}
        out = text[:self.tokens[0][1]] + self._run(0, count) + text[self.tokens[count - 1][2]:]

        def start_of_body(match):
            body = int(match.group(1))
            return "".join(" %s_cbridge_slot %s %s = {0};" % (
                cls, name, _CLEANUP % (cls + "_cbridge_slot_end"))
                for (at, _, cls), name in self.slots.items() if at == body) + \
                self.prologue.get(body, "")
        return re.sub("\0(\\d+)\0", start_of_body, out)

    def _join_scopes(self, text):
        """Color::Red -> Color_Red, the name it has in C."""
        def join(match):
            name = re.sub(r"^arduino_", "", match.group(0).replace("::", "_"))
            self.scoped[name] = match.group(0)
            return name
        out, last = [], 0
        for match in _TOKEN.finditer(text):
            if match.lastgroup in ("skip", "text"):
                out += [_SCOPED.sub(join, text[last:match.start()]), match.group(0)]
                last = match.end()
        # spaces are 'skip' tokens, so scoped names never span two pieces
        return "".join(out) + _SCOPED.sub(join, text[last:])

    def _join_templates(self, text):
        """Ring<int, 4> -> Ring_int_4, a typedef on the C++ side."""
        out, last = [], 0
        for match in _TOKEN.finditer(text):
            if match.group(0).startswith("std_") and text[match.end():match.end() + 1] == "<" and \
                    match.group(0) in self.scoped:
                self.classes.problem("%s:%d: C cannot use %s; use it in a class or a .cpp file" % (
                    self.label, line_of(text, match.start()), self.scoped[match.group(0)]))
            if match.lastgroup != "word" or match.start() < last or \
                    text[:match.start()].rstrip()[-1:] == "." or \
                    not self.classes.is_class_template(match.group(0)):
                continue
            found = re.compile(r"\s*<((?:[^<>;{}]|<[^<>;{}]*>)*)>").match(text, match.end())
            if not found:
                continue
            inner = re.sub(r"\w+", lambda m: self.scoped.get(m.group(0), m.group(0)), found.group(1))
            name = match.group(0)
            out += [text[last:match.start()], self.classes.template_alias(
                "%s<%s>" % (self.scoped.get(name, name), " ".join(inner.split()))),
                "\n" * found.group(0).count("\n")]
            last = found.end()
        return "".join(out) + text[last:]

    def _cpp(self, i, end):
        """The C++ text of tokens i to end, for use on the C++ side."""
        if i >= end:
            return ""
        text = self.text[self.tokens[i][1]:self.tokens[end - 1][2]]
        text = re.sub(r"[A-Za-z_]\w*", lambda m: self.scoped.get(m.group(0), m.group(0)), text)
        return " ".join(_TOKEN.sub(lambda m: " " if m.lastgroup == "skip" else m.group(0),
                                   text).split("\n"))

    # -- tokens -----------------------------------------------------------
    def _match_brackets(self):
        self.partner, stack, self.file_scope = {}, [], []
        self.parent = []  # for each token: the bracket it is in, or None
        self.body = []    # for each token: the '{' of the function it is in, or None
        for i, (token, _, _, kind) in enumerate(self.tokens):
            closes = kind == "op" and token in _CLOSE and stack and \
                _OPEN[self.tokens[stack[-1]][0]] == token
            if closes:
                start = stack.pop()
                self.partner[start], self.partner[i] = i, start
            outer = [s for s in stack if self.tokens[s][0] != "{" or self._at(s - 1) != '"C"']
            self.file_scope.append(not outer)
            self.parent.append(stack[-1] if stack else None)
            self.body.append(outer[0] if outer and self._at(outer[0]) == "{" else None)
            if kind == "op" and token in _OPEN:
                stack.append(i)

    def _append(self, text, i):
        """Add C++ text as tokens after the file, as if written at token i."""
        if (text, i) in self.appended:
            return self.appended[text, i]
        key, first = (text, i), len(self.tokens)
        text, start = self._join_scopes(text), len(self.text) + 1
        self.text += " " + text
        stack = []
        for match in _TOKEN.finditer(text):
            if match.lastgroup == "skip":
                continue
            k, token = len(self.tokens), match.group(0)
            self.tokens.append((token, start + match.start(), start + match.end(), match.lastgroup))
            self.directive.append(None)
            self.file_scope.append(False)
            self.body.append(self.body[i])
            if token in _CLOSE and stack:
                self.partner[k] = stack.pop()
                self.partner[self.partner[k]] = k
            self.parent.append(stack[-1] if stack else self.parent[i])
            if token in _OPEN:
                stack.append(k)
        self.appended[key] = first, len(self.tokens)
        return self.appended[key]

    def _at(self, i):
        return self.tokens[i][0] if 0 <= i < len(self.tokens) else ""

    def _is_word(self, i):
        return 0 <= i < len(self.tokens) and self.tokens[i][3] == "word"

    def _gap(self, i):
        """The spaces and comments between token i and the next one."""
        if i + 1 >= len(self.tokens):
            return ""
        return self.text[self.tokens[i][2]:self.tokens[i + 1][1]]

    def _newlines(self, i, j):
        """Line breaks dropped when tokens i to j (exclusive) are replaced."""
        if i >= j:
            return ""
        return "".join(re.findall(r"\\\n|\n", self.text[self.tokens[i][1]:self.tokens[j - 1][2]]))

    def _line(self, i):
        return line_of(self.text, self.tokens[i][1])

    def _find(self, i, end, stops):
        """First of the stop tokens from i on that is not inside brackets."""
        while i < end and self._at(i) not in stops:
            if self._at(i) == "<" and self._at(i - 2) in (".", "->") and "," in stops:
                i = self._template_end(i, end)  # x.f<a, b>(c)
            else:
                i = self.partner.get(i, i) + 1 if self._at(i) in _OPEN else i + 1
        return min(i, end)

    def _template_end(self, i, end):
        """The token after '<...>' at token i if a call follows, else just the next token."""
        j = i + 1
        while j < end and self._at(j) not in (">", ";", "&&", "||", "=", ")"):
            j = self.partner.get(j, j) + 1 if self._at(j) in _OPEN else j + 1
        return j + 1 if self._at(j) == ">" and self._at(j + 1) == "(" else i + 1

    def _starts_statement(self, i):
        if i == 0 or self._at(i - 1) in (";", "{", "}", ":"):
            return True
        return self.directive[i - 1] is not None and self.directive[i - 1] != self.directive[i]

    def _is_statement(self, i):
        """Does a statement start here, so that the value of the expression is not used?"""
        parent = self.parent[i]
        if parent is None or self._at(parent) != "{" or \
                self._at(parent - 1) in ("=", ",", "{", "(", "]", "return"):
            return False
        if self._at(i - 1) == ":":
            j = i - 2
            while j > parent and self._at(j) not in (";", "{", "}", "?"):
                j = self.partner.get(j, j) - 1 if self._at(j) in _CLOSE else j - 1
            if self._at(j) == "?":
                return False
        return self._is_alone(i)

    def _warn(self, i, message):
        if not self.peeking:
            self.classes.problem("%s:%d: %s" % (self.label, self._line(i), message))

    # -- declarations -------------------------------------------------------
    def _is_prototype(self, i):
        """Is the '(' at i a parameter list, as opposed to constructor arguments?"""
        first = self._at(i + 1)
        if first == ")" or first in ("const", "struct", "enum", "union", "..."):
            return True
        if not self._is_word(i + 1):
            return False
        is_type = first in _BUILTIN or self.classes.is_type(first) or self.classes.type(first)
        return bool(is_type) and self._at(i + 2) != "("

    def _declarations(self):
        """Fill declared: {name: [Declared]} of variables and parameters."""
        i = 0
        while i < len(self.tokens):
            if not self._is_word(i) or self._at(i - 1) in (".", "->"):
                i += 1
                continue
            word, start = self._at(i), i
            if word == "auto":
                i = self._auto(i)
                continue
            if word in ("struct", "union", "enum") and self._is_word(i + 1):
                i += 1
                cls, known = self.classes.type(self._at(i)), True
            else:
                cls = self.classes.type(word)
                known = cls is not None or word in _BUILTIN or self.classes.is_type(word)
            i += 1
            if known:
                first = start
                while self._at(first - 1) in _TYPE_WORDS:
                    first -= 1
                base = self._cpp(first, i)
                if self._at(i) == "{" and i in self.partner:  # struct { ... } x;
                    self._declarators(self.partner[i] + 1, cls, False, base)
                self._declarators(i, cls, self._at(first - 1) == "extern", base)

    def _scope_end(self, i):
        """The token where a variable declared at token i is gone."""
        parent = self.parent[i]
        if parent is None or self._at(parent) == "{" and self.file_scope[i]:
            return len(self.tokens) + 10 ** 6  # also for tokens added later
        end = self.partner.get(parent, len(self.tokens))
        if self._at(parent) == "(":
            if self._at(end + 1) == "{":
                return self.partner.get(end + 1, end)
            if self._at(parent - 1) in ("for", "if", "while", "switch"):
                return self._find(end + 1, len(self.tokens), (";",))
        return end

    def _declare(self, name, value, type_, reference=False):
        self.declared.setdefault(self._at(name), []).append(
            Declared(name, self._scope_end(name), value, type_, reference))

    def _auto(self, i):
        """'auto x = ...': find the type of the value."""
        j, marks = i + 1, ""
        while self._at(j) in ("*", "&", "const"):
            marks += self._at(j) if self._at(j) != "const" else ""
            j += 1
        if not self._is_word(j) or self._at(j + 1) not in ("=", ":"):
            return i + 1
        const = "const " if self._at(i - 1) == "const" else ""
        if self._at(j + 1) == ":" and self._at(self.parent[j] - 1 if self.parent[j] else 0) == "for":
            self._declare(j, self._element(j), None, True)
            return j + 1
        start, end = j + 2, self._find(j + 2, len(self.tokens), (",", ";", ")"))
        text, value = self._whole(start, end)
        if value:
            stars = value.pointers
            if not stars and not marks:
                self.classes.needs_size(value.cls)
            self.auto[i] = value.cls + " *" * (0 if "*" in marks or "&" in marks else stars)
            self._declare(j, Value(value.cls, stars, address=self._at(j) if marks == "&" else None),
                          const + value.cls + " *" * stars, marks == "&")
        else:
            found = self.classes.type_of(*self._capture(start, end)[:2]) if \
                self._capture(start, end) else None
            self.auto[i] = found or "__auto_type"
            if marks and not found:
                self.auto[i] = "__typeof__(%s%s)" % ("*" if "*" in marks else "", text)
            if "*" in marks and found:
                self.auto[i] = found.rstrip("* ")
            self._declare(j, None, const + found if found else None, marks == "&")
        return j + 1

    def _element(self, i):
        """The object that the variable at token i of 'for (x : list)' stands for."""
        if self._is_word(i + 2) and self._at(i + 3) == ")":
            value = self._value(i + 2)
            if value and value.pointers:
                return Value(value.cls, value.pointers - 1,
                             address=self._at(i) if value.pointers == 1 else None)
        return None

    def _declarators(self, i, cls, external, base):
        """Read '*a, b[4] = {...}, *c' starting at token i. base: the C++ type before it."""
        while True:
            stars, reference, dims = "", False, []
            while self._at(i) in ("*", "const", "volatile", "&"):
                if self._at(i) == "&":
                    if not self._is_word(i + 1) or \
                            self._at(i + 2) not in ("=", ",", ")", ":", "["):
                        return
                    reference = True
                else:
                    stars += " " + self._at(i)
                i += 1
            if not self._is_word(i) or self._at(i + 1) not in ("[", "=", ",", ";", ")", "(", ":", "{"):
                return
            name, pointers = i, stars.count("*")
            i += 1
            if self._at(i) == "(":
                if i not in self.partner or not cls or pointers or self._is_prototype(i):
                    return
                i = self.partner[i] + 1
            while self._at(i) == "[" and i in self.partner:
                dims.append(self._cpp(i, self.partner[i] + 1))
                i = self.partner[i] + 1
            whole = cls and not pointers
            if self._at(i) == ":" and self._at((self.parent[name] or 0) - 1) == "for" and \
                    (reference or cls):
                self._declare(name, Value(cls, pointers, address=self._at(name)) if cls else None,
                              base + stars, True)
                return
            # C++ defines the objects at file scope, with functions of their own
            if not (whole and not dims and not external and self.file_scope[name] and
                    self.classes.is_object_class(cls)):
                type_ = base + stars
                if dims and self._in_parameters(name):
                    type_ = "cbridge_type<%s%s> *" % (type_, "".join(dims[1:])) if dims[1:] \
                        else type_ + " *"
                else:
                    type_ += "".join(dims)
                value = Value(cls, pointers + len(dims), address=self._at(
                    name) if reference else None) if cls else None
                self._declare(name, value, type_, reference)
            if whole and not reference and (dims or not self.file_scope[name]):
                self.classes.needs_size(cls)
            if self._at(i) == "{" and not (whole and self.classes.is_object_class(cls)):
                self.replace[i] = "= {", i + 1  # int a{1};
            if self._at(i) in ("=", "{"):
                i = self._find(i, len(self.tokens), (",", ";", ")"))
            if self._at(i) != ",":
                return
            i += 1  # the next parameter starts with a type and ends this loop

    def _in_parameters(self, i):
        while i >= 0:
            if self._at(i) in _CLOSE:
                i = self.partner.get(i, i)
            elif self._at(i) in _OPEN:
                return self._at(i) == "("
            i -= 1
        return False

    # -- functions of the C files -----------------------------------------------
    def _signatures(self):
        """Find the functions that are declared or defined in this file."""
        for i in range(1, len(self.tokens)):
            if self._at(i + 1) != "(" or not self.file_scope[i] or not self._is_word(i) or \
                    self.directive[i] or i + 1 not in self.partner:
                continue
            start = i
            while not self._starts_statement(start) and (
                    self._is_word(start - 1) or self._at(start - 1) in ("*", "&")):
                start -= 1
            close = self.partner[i + 1]
            after = self._at(close + 1)
            if start == i or not self._starts_statement(start) or after not in ("{", ";") or \
                    self._at(start) == "typedef" or after == ";" and not self._is_prototype(i + 1):
                continue
            result = self._parameter(start, i, named=False)
            params, j = [], i + 2
            while j < close and not (close == i + 3 and self._at(j) == "void"):
                stop = self._find(j, close, (",",))
                params.append(self._parameter(j, stop))
                j = stop + 1
            if result is None:
                continue
            static = "static" in [self._at(k) for k in range(start, i)]
            self.functions.append((Function(
                self._at(i), result, None if None in params else params, static), i,
                close + 1 if after == "{" else None))

    def _parameter(self, i, end, named=True):
        """Read 'const String &s = "x"' in tokens i to end."""
        stop, default = self._find(i, end, ("=",)), None
        if stop < end:
            default = self._cpp(stop + 1, end)
        words, pointers, reference, const, name = [], 0, False, False, None
        j = i
        while j < stop:
            token = self._at(j)
            if token == "*":
                pointers += 1
            elif token == "&":
                reference = True
            elif token == "[" and j in self.partner and name is not None:
                pointers, j = pointers + 1, self.partner[j]
                if self._at(j + 1) == "[":
                    return None
            elif token == "const":
                const |= not pointers
            elif token in ("static", "inline", "extern", "volatile"):
                pass
            elif self._is_word(j):
                is_type = token in _TYPE_WORDS or not [w for w in words if w not in (
                    "struct", "union", "enum")]
                if is_type and name is None:
                    words.append(token)
                elif named and name is None:
                    name = j
                else:
                    return None  # a macro such as IRAM_ATTR; or not a declaration
            else:
                return None
            j += 1
        if not words:
            return None
        cls = self.classes.type(words[-1])
        type_ = self.classes.canonical(" ".join(self.scoped.get(w, w) for w in words))
        if pointers and const:
            type_ = "const " + type_
        return Parameter(type_ + " " * bool(pointers) + "*" * pointers, cls, pointers, reference,
                         const, name, default)

    def _is_object(self, parameter):
        """Passed or returned by value where C only has a pointer."""
        return bool(parameter.cls and not parameter.pointers and not parameter.reference and
                    self.classes.is_object_class(parameter.cls))

    def _c_name(self, function):
        """Overloads need different names in C."""
        if len(self.classes.own_functions(self.path, function.name)) < 2 or not function.params:
            return function.name
        return function.name + "__" + "_".join(
            re.sub(r"\W+", "_", t.replace("*", "p").replace("&", "r")) for t in function.key)

    def _rewrite_signature(self, function, name, body):
        """String f(String &a, String b, int c = 1) becomes
        String *f(String *cbridge_out, String *a, const String *cbridge_in_b, int c)."""
        result, made = function.result, self._c_name(function)
        if self._is_object(result):
            self.classes.needs_size(result.cls)
            made = "*" + made
            empty = self.partner[name + 1] == name + 2 or self._at(name + 2) == "void" and \
                self.partner[name + 1] == name + 3
            self.replace[name + 1] = "(%s *cbridge_out%s" % (result.cls, "" if empty else ", "), \
                self.partner[name + 1] if empty else name + 2
        elif result.reference:
            self.replace[name - 1] = "*", name
        if made != function.name:
            self.replace[name] = made, name + 1
        if function.params is None:
            return
        j, close, copies = name + 2, self.partner[name + 1], ""
        for p in function.params:
            stop = self._find(j, close, (",",))
            last = self._find(j, stop, ("=",))
            if last < stop:
                self.replace[last] = "", stop
            if p.reference:
                mark = next(k for k in range(j, last) if self._at(k) == "&")
                self.replace[mark] = "*", mark + 1
            elif self._is_object(p):
                self.classes.needs_size(p.cls)
                word = self._at(p.name) if p.name else ""
                self.replace[j] = "const %s *%s" % (p.cls, "cbridge_in_" + word if word else ""), last
                if word:
                    copies += " %s %s %s, *cbridge_%s __attribute__((unused)) = %s_cbridge_copy(&%s, " \
                        "cbridge_in_%s);" % (p.cls, word, _CLEANUP % (p.cls + "_cbridge_end"), word,
                                             p.cls, word, word)
            j = stop + 1
        if body is not None and copies:
            self.prologue[body] = copies

    def _slot(self, cls, i):
        """Storage for a temporary object, made at token i. It lives until the function
        returns or gets here again."""
        self.classes.needs_size(cls)
        key = (self.body[i], i, cls)
        name = self.slots.get(key) or "cbridge_t%d" % len(self.slots)
        if not self.peeking:
            self.slots[key] = name
        return "%s_cbridge_slot_use(&%s)" % (cls, name)

    def _temporary(self, cls, arguments, i):
        """C expression for the address of a new object."""
        arguments = ", " + arguments if arguments.strip() else ""
        if self.body[i] is None or not self.classes.is_object_class(cls):
            return "%s_cbridge_temp(%s)" % (cls, arguments[2:])
        target = self._target(i)
        return "%s_cbridge_init(%s%s)" % (cls, target or self._slot(cls, i), arguments)

    def _target(self, i):
        """Where the object made at token i should go, if it is not a temporary."""
        return self.target[1] if self.target and self.target[0] == i else None

    def _own_call(self, i, end, chain=True):
        """Call of a function of the C files at token i."""
        function_list = self.classes.own_functions(self.path, self._at(i))
        close = self.partner[i + 1]
        pieces = self._pieces(i + 2, close)
        function = self._choose(i, function_list, pieces)
        if function is None:
            return None
        if isinstance(function, str):  # _Generic
            return function, close + 1, None
        out, result = "", function.result
        # two results of the same C++ function would overwrite each other
        repeated, self.repeated = self.repeated, self._repeats(i + 2, close)
        if self._is_object(result):
            target = self._target(i) if close + 1 == end else None
            out = (target or self._slot(result.cls, i)) + (", " if function.params else "")
        if function.params is None or len(function.params) < len(pieces):
            inner = self._run(i + 2, close)
        else:
            inner = self._gap(i + 1)
            for n, p in enumerate(function.params):
                if n < len(pieces):
                    j, stop = pieces[n]
                    inner += self._own_argument(p, j, stop) + self._gap(stop - 1)
                    if stop < close:
                        inner += "," + self._gap(stop)
                else:
                    inner += (", " if n else "") + self._own_argument(p, *self._append(p.default, i))
        self.repeated = repeated
        call = "%s%s(%s%s)" % (self._c_name(function), self._gap(i), out, inner)
        value = Value(result.cls, result.pointers) if result.cls else None
        if out or result.reference:
            if value and not value.pointers:
                value.address = call
            call = "(*%s)" % call
        if not chain:
            return call, close + 1, value
        return self._chain(call, close + 1, end, value)

    def _repeats(self, i, end):
        before, self.calls = self.calls, {}
        for k in range(i, end):
            if self._is_word(k) and self._at(k - 1) not in (".", "->"):
                self._peek(k, end)
        counts, self.calls = Counter(self.calls.values()), before
        return any(n > 1 for n in counts.values())

    def _own_argument(self, p, i, end):
        if p.cls and not p.pointers and (p.reference or self._is_object(p)):
            text, value = self._whole(i, end)
            if value and not value.pointers and not value.text:
                base = self.classes.base(value, {p.cls}) if value.cls != p.cls else None
                address = value.address or "&" + text
                if value.cls == p.cls:
                    if self.repeated and value.address and self.classes.is_object_class(p.cls):
                        return "%s_cbridge_copy(%s, %s)" % (p.cls, self._slot(p.cls, i), address)
                    return address
                if base:
                    return "%s(%s)" % (base, "" if value.name else address)
            return self._temporary(p.cls, self._argument(i, end), i)
        if p.cls and not p.pointers and not p.reference and self._is_scalar(i, end) and \
                self.classes.constructor(p.cls):
            return "(*%s_cbridge_temp(%s))" % (p.cls, self._run(i, end))
        if p.reference:
            if end - i == 1 and self._is_word(i) or not p.const:
                return "&" + self._run(i, end)
            return "&(%s){%s}" % (p.type, self._run(i, end))
        text, value = self._whole(i, end)
        if value and value.text is False and value.cls == "String" and not value.pointers and \
                p.type == "const char *":
            return self._argument(i, end)
        return text

    def _pieces(self, i, end):
        out = []
        while i < end:
            stop = self._find(i, end, (",",))
            out.append((i, stop))
            i = stop + 1
        return out

    def _kind(self, i, end):
        """What an argument is, as far as overloads care."""
        if end - i == 1 and self.tokens[i][3] == "text":
            return "text" if self._at(i)[0] == '"' else "char"
        if end - i == 1 and self.tokens[i][3] == "number":
            return "double" if re.search(r"\.|^\d+[eE]", self._at(i)) else "int"
        _, value = self._whole(i, end)
        if value:
            return value.cls + "*" * value.pointers
        variable = self._variable(i) if end - i == 1 and self._is_word(i) else None
        return variable.type if variable else None

    def _choose(self, i, functions, pieces):
        """The overload a call means: a Function, C text choosing it, or None."""
        fits = [f for f in functions if f.params is None or
                f.needed() <= len(pieces) <= len(f.params)]
        if len(functions) < 2 or not fits:
            return functions[0] if functions else None
        for n, piece in enumerate(pieces):
            kind = self._kind(*piece)
            if len(fits) < 2 or kind is None:
                continue
            types = [self.classes.canonical(re.sub(r"^const ", "", f.params[n].type)) for f in fits]
            wanted = self.classes.canonical(re.sub(r"^const ", "", kind))
            for better in ([t == wanted for t in types],
                           [kind == "text" and t in ("char *", "char*") for t in types],
                           [kind == "text" and t == "String" for t in types],
                           [kind.rstrip("*") == (f.params[n].cls or "") and
                            kind.count("*") == f.params[n].pointers for f in fits]):
                if any(better):
                    fits = [f for f, good in zip(fits, better) if good]
                    break
        if len(fits) == 1:
            return fits[0]
        arguments = [self._run(*piece) for piece in pieces]
        return self.classes.dispatch(
            [(self._c_name(f), [p.type for p in f.params[:len(pieces)]]) for f in fits], arguments)

    def _definition(self, i, end):
        """Translate 'DHT dht(2, DHT11);' at token i. Returns (text, next token) or None."""
        start = i
        while self._at(i) in ("static", "const"):
            i += 1
        if not self._is_word(i) or not self._is_word(i + 1):
            return None
        cls = self.auto.get(i) if self._at(i) == "auto" else self.classes.type(self._at(i))
        if cls is None or self.classes.type(cls) is None:
            return None
        cls = self.classes.type(cls)
        stop = self._find(i, end, (";",))
        if stop == end:
            return None
        parts, j = [], i + 1  # (name token, dimensions, arguments or None, initial value)
        while True:
            if not self._is_word(j):
                return None  # also '*p': a pointer is a plain C variable
            name, k = j, j + 1
            while self._at(k) == "[" and k in self.partner:
                k = self.partner[k] + 1
            dims, arguments, initial = (name + 1, k), None, None
            if self._at(k) == "(":
                if k not in self.partner or self._is_prototype(k):
                    return None
                arguments, k = (k + 1, self.partner[k]), self.partner[k] + 1
            elif self._at(k) == "=" or self._at(k) == "{":
                after = self._find(k, stop, (",",))
                brace = k + (self._at(k) == "=")
                if self._at(brace) == "{":
                    if not self.classes.is_object_class(cls):
                        return None
                    arguments = (brace + 1, self.partner[brace])
                elif self._class_at(k + 1) == cls and \
                        self.partner.get(k + 2) == after - 1 and self._at(k + 2) == "(":
                    arguments = (k + 3, after - 1)  # T x = T(args) is T x(args)
                else:
                    initial = (k + 1, after)
                k = after
            parts.append((name, dims, arguments, initial))
            if k == stop:
                break
            if self._at(k) != ",":
                return None
            j = k + 1
        plain = not self.classes.is_object_class(cls)
        if plain and not any(arguments or initial and self._is_scalar(*initial)
                             for _, _, arguments, initial in parts):
            return None  # a struct C knows
        if self.file_scope[i]:
            for name, dims, arguments, initial in parts:
                if dims[0] != dims[1] and arguments:  # a list of elements
                    size = "[%d]" % len(self._pieces(*arguments)) if dims[1] - dims[0] == 2 \
                        else self._cpp(*dims)
                    self.classes.define(self._at(name), cls, size, self._cpp(*arguments), True)
                else:
                    self.classes.define(self._at(name), cls, self._cpp(*dims),
                                        self._cpp(*(arguments or initial or (0, 0))))
            return self._newlines(start, stop + 1), stop + 1
        out, special = [], False
        static = "static" in (self._at(start), self._at(start + 1)) and start < i
        for name, dims, arguments, initial in parts:
            word = self._at(name)
            if plain:
                text = self._plain(cls, arguments, initial)
                out.append(word + (" = " + text if text else ""))
            elif static or dims[0] != dims[1]:
                special = True
                out.append(self._special(cls, word, dims, arguments, initial, static))
            else:
                text = self._initialize(cls, "&" + word, arguments, initial)
                out.append("%s __attribute__((cleanup(%s_cbridge_end))), *cbridge_%s "
                           "__attribute__((unused)) = %s" % (word, cls, word, text))
        if special or not plain and self._at(self.parent[start]) == "{":  # one statement each
            text = " ".join(t if t.endswith((";", "}")) else "%s %s;" % (cls, t) for t in out)
        else:
            text = "%s%s %s;" % ("static " if static and plain else "", cls, ", ".join(out))
        missing = self._newlines(start, stop + 1).count("\n") - text.count("\n")
        return text + "\n" * missing, stop + 1

    def _special(self, cls, word, dims, arguments, initial, static):
        """An array of objects, or a static one, inside a function."""
        size, made, address = self._run(*dims), [], "&" + word
        if size:
            elements = self._pieces(*arguments) if arguments else []
            if dims[1] - dims[0] == 2:
                size = "[%d]" % len(elements)
            for n, (i, end) in enumerate(elements):
                made.append(self._initialize(cls, "(%s *)%s + %d" % (cls, word, n), None, (i, end)))
            if size == "[%d]" % len(elements):
                made.append("(cbridge_array){%s, %d}" % (word, len(elements)))
            else:
                made.append("%s_cbridge_init_all((%s *)%s, %d, sizeof(%s) / sizeof(%s))" % (
                    cls, cls, word, len(elements), word, cls))
        else:
            made.append(self._initialize(cls, address, arguments, initial))
        if static:
            return "static %s %s%s; static char cbridge_is_%s; if (!cbridge_is_%s) " \
                "{ cbridge_is_%s = 1; %s; }" % (cls, word, size, word, word, word, "; ".join(
                    "(void)" + m for m in made))
        return "%s %s%s; cbridge_array cbridge_%s %s = (%s);" % (
            cls, word, size, word, _CLEANUP % (cls + "_cbridge_end_all"), ", ".join(made))

    def _class_at(self, i):
        return self.classes.type(self._at(i)) if self._is_word(i) else None

    def _initialize(self, cls, address, arguments, initial):
        """Constructor call for the object at address."""
        if initial:
            before, self.target = self.target, (initial[0], address)
            text, value = self._whole(*initial)
            self.target = before
            if value and value.cls == cls and not value.pointers and not value.text:
                made = value.address or "&" + text
                if address in made:
                    return made  # it was made there
                return "%s_cbridge_copy(%s, %s)" % (cls, address, made)
            return "%s_cbridge_init(%s, %s)" % (cls, address, self._argument(*initial))
        inner = self._arguments(*arguments, self.classes.constructor(cls)) if arguments else ""
        return "%s_cbridge_init(%s%s%s)" % (cls, address, ", " if inner.strip() else "", inner)

    def _plain(self, cls, arguments, initial):
        if arguments:
            return "(*%s_cbridge_temp(%s))" % (
                cls, self._arguments(*arguments, self.classes.constructor(cls)))
        if initial and self._is_scalar(*initial) and self.classes.constructor(cls):
            return "(*%s_cbridge_temp(%s))" % (cls, self._run(*initial))
        return self._run(*initial) if initial else ""

    # -- expressions --------------------------------------------------------
    def _run(self, i, end):
        out, first = [], i
        while i < end:
            result = self.replace.get(i)
            if result is None and (i == first or self._at(i - 1) in (
                    "=", "return", "(", ",", "[", ";", "{", "}", "else", "do", ")") or
                    self._at(i - 1) in _SEPARATORS):
                result = self._in_cpp(i, end)
            if result is None and self._is_word(i):
                if self._starts_statement(i) or self._at(i) in ("return", "for"):
                    result = self._statement(i, end)
                if result is None and self._at(i) == "auto" and i in self.auto:
                    result = self.auto[i], i + 1
                if result is None:
                    text, after, value = self._expression(i, end)
                    result = self._use(i, end, text, after, value)
                text, after = result
                if text.startswith("(*") and self._at(after) == ";" and self._is_alone(i):
                    result = text[2:-1], after  # the result is not used
            text, after = result or (self._at(i), i + 1)
            if text == "{" and i in self.partner and self.body[self.partner[i] - 1] == i and \
                    self._at(i - 1) == ")":
                text += "\0%d\0" % i
            out.append(text)
            if after < end:
                out.append(self._gap(after - 1))
            i = after
        return "".join(out)

    def _is_alone(self, i):
        before = self._at(i - 1)
        return self._starts_statement(i) or before in ("else", "do") or before == ")" and \
            self._at(self.partner.get(i - 1, 0) - 1) in ("if", "for", "while")

    def _constant(self, i):
        """The value of a constant at token i, if C needs a literal there."""
        value = self.classes.constant(self._at(i))
        earlier = [d.at for d in self.declared.get(self._at(i), []) if d.at <= i <= d.end]
        if value is None or self._at(i - 1) == "&" or i in earlier or \
                earlier and not self.file_scope[earlier[-1]]:
            return None
        j = i - 1
        while j >= 0 and self._at(j) not in (";", "{", "}", "case"):
            if self._at(j) == "[" and self.partner.get(j, -1) > i:
                return value
            j = self.partner.get(j, j) - 1 if self._at(j) in _CLOSE else j - 1
        return value if self._at(j) == "case" and ":" not in [
            self._at(k) for k in range(j, i)] or self.file_scope[i] else None

    def _is_scalar(self, i, end):
        """Is this a number or a constant such as CRGB::Red, which C++ would convert to a
        class through its constructor?"""
        return end - i == 1 and (self.tokens[i][3] == "number" or self._at(i) in self.scoped)

    def _statement(self, i, end):
        if self._at(i) == "return" and self.body[i] is not None:
            return self._return(i, end)
        if self._at(i) == "for" and self._at(i + 1) == "(":
            return self._range_for(i, end)
        return self._reference(i, end) or self._definition(i, end)

    def _return(self, i, end):
        function = [f for f, _, body in self.functions if body == self.body[i]]
        stop = self._find(i, end, (";",))
        if not function or stop <= i + 1:
            return None
        result = function[0].result
        if result.reference:
            return "return %s" % self._address(i + 1, stop), stop
        if not self._is_object(result):
            return None
        made = self._initialize(result.cls, "cbridge_out", None, (i + 1, stop))
        return "return " + made, stop

    def _address(self, i, end):
        text, value = self._whole(i, end)
        if value and not value.pointers:
            if value.text:
                return self._temporary("String", text, i)
            return value.address or "&" + text
        return "&" + text if end - i == 1 else "&(%s)" % text

    def _reference(self, i, end):
        """String &x = ...; is a pointer in C."""
        stop = self._find(i, end, ("=", ";", "("))
        if self._at(stop) != "=" or self._at(stop - 2) != "&" or stop - i < 3 or \
                not self._is_word(stop - 1) or not all(self._is_word(k) or self._at(k) == "*"
                                                       for k in range(i, stop - 2)):
            return None
        last = self._find(stop, end, (";",))
        return "%s *%s = %s" % (self._run(i, stop - 2), self._at(stop - 1),
                                self._address(stop + 1, last)), last

    def _range_for(self, i, end):
        """for (int x : list)"""
        close = self.partner.get(i + 1, i)
        colon = self._find(i + 2, close, (":", ";", "?"))
        if colon >= close or self._at(colon) != ":":
            return None
        name = colon - 1
        word, items = self._at(name), self._run(colon + 1, close)
        value = self._value(colon + 1) if close == colon + 2 and self._is_word(colon + 1) else None
        if value and not value.pointers:
            self._warn(i, "for (... : %s) only works with arrays in C" % self._at(colon + 1))
        count = "sizeof(%s) / sizeof((%s)[0])" % (items, items)
        variable = [d for d in self.declared.get(word, []) if d.at == name]
        lines = self._newlines(i, close + 1)
        if variable and variable[0].reference:
            return "for (__typeof__(&(%s)[0]) %s = (%s), cbridge_e_%s = %s + %s; %s < cbridge_e_%s; " \
                "%s++)%s" % (items, word, items, word, word, count, word, word, word, lines), close + 1
        type_ = re.sub(r"\bconst ", "", self._run(i + 2, name))
        return "for (%s %s, *cbridge_p_%s = (%s *)(%s), *cbridge_e_%s = cbridge_p_%s + %s; " \
            "cbridge_p_%s < cbridge_e_%s && ((%s = *cbridge_p_%s), 1); cbridge_p_%s++)%s" % (
                type_, word, word, type_, items, word, word, count, word, word, word, word, word,
                lines), close + 1

    # -- expressions that need C++ --------------------------------------------
    def _peek(self, i, end):
        """_expression without any effect."""
        before, self.peeking = self.peeking, True
        target, self.target = self.target, None
        try:
            return self.classes.quietly(lambda: self._expression(i, end))
        finally:
            self.peeking, self.target = before, target

    def _whole_quietly(self, i, end):
        before, self.peeking = self.peeking, True
        value = self.classes.quietly(lambda: self._whole(i, end))[1]
        self.peeking = before
        return value

    def _needs_cpp(self, i, end):
        """The token that makes tokens i to end more than C can express, or None."""
        if (i, end) not in self.hard:
            self.hard[i, end] = self._find_hard(i, end)
        return self.hard[i, end]

    def _find_hard(self, i, end):
        tokens = [self._at(k) for k in range(i, end)]
        if end - i < 2 or "{" in tokens or not any(self._is_word(k) for k in range(i, end)):
            return None
        native, made = set(), {}
        for k in range(i, end):
            if not self._is_word(k) or self._at(k - 1) in (".", "->") or k in self.replace:
                continue
            if self._is_template_call(k, end):
                return k
            if self.classes.macro_needs_cpp(self._at(k)) and not self._variable(k):
                return k
            self.calls, self.missing = made, False
            _, after, value = self._peek(k, end)
            if self.missing or self._at(k + 1) == "(" and k + 1 in self.partner and \
                    not self._variable(k) and self.classes.is_only_cpp(self._at(k), [
                        self._whole_quietly(*piece) for piece in
                        self._pieces(k + 2, self.partner[k + 1])]):
                return k  # there is no C version of the method or function
            first, pointers = k, value.pointers if value else 0
            if pointers == 1 and first > i and self._at(first - 1) == "*" and (
                    first - 1 == i or self._is_unary(first - 1)):
                first, pointers = first - 1, 0
            if not value or pointers:
                continue
            while first > i and self._at(first - 1) == "(" and after < end and \
                    self.partner.get(after) == first - 1 and not self._is_word(first - 2):
                first, after = first - 1, after + 1
            before = self._at(first - 1) if first > i else ""
            follows = self._at(after) if after < end else ""
            if before in ("++", "--"):
                return k
            if follows in (".", "->") and first != k:
                return k  # (*p).x() or (a).x()
            if before in ("*", "&", "-", "+") and (first - 1 == i or self._is_unary(first - 1)):
                if before == "&":
                    continue  # its address is a plain pointer
            if value.cls == "String" and follows in ("==", "!=", "+=") and first == k:
                native.add(after + 1)
            elif follows in _OPERATORS:
                return k
            if before in _OPERATORS - {"(", "["} and k not in native and first not in native:
                return k
        for function, count in Counter(made.values()).items():
            if count > 1:  # the second result would overwrite the first
                return next(k for k in made if made[k] == function)
        return None

    def _is_unary(self, i):
        return self.tokens[i - 1][3] == "op" and self._at(i - 1) not in (")", "]") or \
            self._at(i - 1) in _KEYWORDS

    def _in_cpp(self, i, end):
        """If an expression starting at token i needs C++: (call doing it, next token)."""
        if self.peeking or self.body[i] is None or self.directive[i] or \
                self._at(i) in _KEYWORDS or self._at(i) in (";", "{", "}", ")", "]", ",", ":", "?"):
            return None
        alone = self._is_statement(i)
        if self._at(i - 1) == ")" and not alone or \
                self._at(i - 1) in (";", "{", "}", ":") and not alone and \
                self._at(self.parent[i]) == "{" and self._at(i - 1) != "{" and \
                self._at(i - 1) != ":":
            return None
        if self._is_word(i) and self._is_word(i + 1) and self._at(i) not in ("new", "delete"):
            return None  # a declaration
        if any(d.at == i for d in self.declared.get(self._at(i), [])):
            return None  # 'b' in 'int a = 1, b = 2'
        ends = [self._find(i, end, {";"} | _CLOSE if alone else {";", ","} | _CLOSE)]
        if self._at(i - 1) in _SEPARATORS and not alone:
            ends = []
        if not alone:
            ends.append(self._find(i, end, {";", ","} | _CLOSE | _SEPARATORS))
        reason = None
        for stop in ends:
            if self._needs_cpp(i, stop) is not None:
                found = self._thunk(i, stop, alone) or self._conditional(i, stop)
                if found:
                    return found[0], stop
                if not alone and stop == ends[-1] and \
                        self.parent[self._needs_cpp(i, stop)] == self.parent[i]:
                    reason = self.pending
        if reason:
            self._warn(i, "this expression needs C++, but %s" % reason)
        return None

    def _question(self, i, end):
        """(token of '?', token of its ':') of 'a ? b : c', or None."""
        question = self._find(i, end, ("?",))
        colon, nested = question + 1, 0
        while colon < end and (nested or self._at(colon) != ":"):
            nested += (self._at(colon) == "?") - (self._at(colon) == ":")
            colon = self.partner.get(colon, colon) + 1 if self._at(colon) in _OPEN else colon + 1
        return (question, colon) if colon < end else None

    def _conditional(self, i, end):
        """condition ? object : object, choosing between two addresses."""
        found = self._question(i, end)
        if not found or self._find(i, found[0], ("=",)) < found[0]:
            return None
        question, colon = found
        sides = [(question + 1, colon), (colon + 1, end)]
        values = [self._whole(*side) for side in sides]
        classes = {v.cls for _, v in values if v and not v.pointers}
        if len(classes) != 1:
            return None
        cls, addresses = classes.pop(), []
        for (text, value), side in zip(values, sides):
            if value and not value.text and not value.pointers:
                addresses.append(value.address or "&" + text)
            else:
                addresses.append(self._temporary(cls, text if value else self._argument(*side),
                                                 side[0]))
        address = "(%s ? %s : %s)" % ((self._run(i, question),) + tuple(addresses))
        return "(*%s)" % address, Value(cls, address=address)

    def _capture(self, i, end):
        """(C++ code, [(name, C++ type, C expression for its address)]) or None."""
        code, captured, k = [], OrderedDict(), i
        while k < end:
            word, after = self._at(k), k + 1
            if self._is_word(k) and self._at(k - 1) not in (".", "->"):
                variable = self._variable(k)
                own = self.classes.own_functions(self.path, word) if not variable else ()
                if variable and self.file_scope[variable.at] and self.classes.constant(word):
                    pass  # C++ gets its value
                elif variable:
                    if variable.type is None:
                        self.pending = "the type of '%s' is not known" % word
                        return None
                    captured[word] = variable.type, word if variable.reference else "&" + word
                elif own:
                    if self._at(k + 1) != "(" or self._is_conditional(i, k):
                        self.pending = "'%s' is a C function; store its result in a variable " \
                                       "first" % word
                        return None
                    call = self._own_value(k, end)
                    if call is None:
                        return None
                    name = "cbridge_v%d" % k
                    captured[name] = call[:2]
                    word, after = name, call[2]
                else:
                    type_ = self.classes.variable_type(word)
                    if type_:
                        captured[word] = type_, "&" + word
                    word = self.scoped.get(word, word)
            code.append(word)
            gap = self._gap(after - 1) if after < end else ""
            code.append(" " if gap and (gap.isspace() or "/" in gap or "\\" in gap) else gap)
            k = after
        return "".join(code), [(name,) + found for name, found in captured.items()]

    def _is_conditional(self, i, k):
        """Is the call at token k skipped depending on what is before it, from token i on?"""
        k -= 1
        while k >= i:
            if self._at(k) in _SEPARATORS:
                return True
            k = self.partner.get(k, k) - 1 if self._at(k) in _CLOSE else k - 1
        return False

    def _own_value(self, k, end):
        """(C++ type, C expression for the address, next token) of a call of a C function."""
        function = self._choose(k, self.classes.own_functions(self.path, self._at(k)),
                                self._pieces(k + 2, self.partner[k + 1]))
        if not isinstance(function, Function) or function.result.type == "void":
            return None
        text, after, value = self._own_call(k, end, chain=False)
        if value and value.address:
            return function.result.type, value.address, after
        if text.startswith("(*"):
            return function.result.type, text[2:-1], after
        return function.result.type, "(%s[1]){%s}" % (function.result.type, text), after

    def _thunk(self, i, end, alone):
        """Run tokens i to end in C++. Returns (C text, Value) or None."""
        self.pending = None
        captured = self._capture(i, end)
        if captured is None:
            return None
        code, variables = captured
        found = self.classes.evaluate(code, [v[:2] for v in variables], alone,
                                      "%s:%d" % (self.label, self._line(i)))
        if found is None:
            return "0", None  # known after the next pass, or an error
        name, value, kind = found
        arguments = [v[2] for v in variables]
        if kind == "object":
            arguments.insert(0, self._target(i) or self._slot(value.cls, i))
        text = "%s%s(%s)" % (name, self._newlines(i, end), ", ".join(arguments))
        if kind in ("object", "pointer"):
            value.address = text
            text = "(*%s)" % text
        return text, value

    def _is_template_call(self, i, end):
        """obj.method<...>(...)"""
        if self._at(i + 1) not in (".", "->") or self._at(i + 3) != "<" or \
                not self._value(i):
            return False
        return self._template_end(i + 3, end) > i + 4

    def _use(self, i, end, text, after, value):
        """An expression on its own: assignments, comparisons and tests of objects."""
        if not value or value.pointers or after in self.replace:
            return text, after
        cls, op = value.cls, self._at(after)
        if op == "=" and not self.classes.is_object_class(cls) and self.classes.constructor(cls):
            stop = self._find(after + 1, end, (";", ",", ")"))
            right, other = self._whole(after + 1, stop)
            if self._is_scalar(after + 1, stop) or other and other.cls != cls:
                right = "(*%s_cbridge_temp(%s))" % (cls, self._argument(after + 1, stop))
            return "%s%s=%s%s" % (text, self._gap(after - 1), self._gap(after), right), stop
        address = value.address or "&" + text
        before = self._at(i - 1)
        if after < end and op == "=" and not value.text and self.classes.is_object_class(cls):
            stop = self._find(after + 1, end, (";", ",", ")"))
            right, other = self._whole(after + 1, stop)
            if other and other.cls == cls and not other.pointers and not other.text:
                right = other.address or "&" + right
            else:
                right = self._temporary(cls, self._argument(after + 1, stop), after + 1)
            return "%s_cbridge_assign(%s, %s)" % (cls, address, right), stop
        if after < end and cls == "String" and op in ("==", "!=", "+="):
            stop = self._find(after + 1, end, (";", ",", ")", "&&", "||", "?", ":"))
            function = "concat" if op == "+=" else "equals"
            if value.text:
                address = self._temporary("String", text, i)
            self.classes.method(Value("String"), function)
            return "%sString_%s(%s, %s)" % ("!" if op == "!=" else "", function, address,
                                            self._argument(after + 1, stop)), stop
        condition = before in ("&&", "||") or before == "(" and self._at(i - 2) in ("if", "while")
        if before == "!" or condition and self._at(after) in (")", "&&", "||"):
            test = self.classes.method(value, "cbridge_bool", optional=True)
            if test:
                return "%s(%s)" % (test.function, "" if value.name else address), after
        return text, after

    def _whole(self, i, end):
        """(text, Value) of tokens i to end; the Value only if they are a single expression."""
        if not self.peeking and i < end and self.body[i] is not None and \
                self._needs_cpp(i, end) is not None:
            found = self._thunk(i, end, False) or self._conditional(i, end)
            if found:
                return found
        if i < end and self._is_word(i):
            text, after, value = self._expression(i, end)
            if after == end:
                return text, value
        if self._at(i) == "(" and self.partner.get(i) == end - 1:
            text, value = self._whole(i + 1, end - 1)
            if value:
                return "(%s)" % text, value
        if self._at(i) in ("&", "*") and end - i > 1 and (
                self._is_word(i + 1) or self.partner.get(i + 1) == end - 1):
            text, value = self._whole(i + 1, end)
            if value and self._at(i) == "&" and not value.text:
                return value.address or "&" + text, Value(value.cls, value.pointers + 1)
            if value and self._at(i) == "*" and value.pointers:
                return "(*%s)" % text, Value(value.cls, value.pointers - 1,
                                             address=text if value.pointers == 1 else None)
        return self._run(i, end), None

    def _is_char(self, i, end):
        """C++ keeps the type char in 'x ? 'a' : 'b''; in C it is an int."""
        found = self._question(i, end)
        if found:
            question, colon = found
            return self._is_char(question + 1, colon) and self._is_char(colon + 1, end)
        if self._at(i) == "(" and self.partner.get(i) == end - 1:
            return self._is_char(i + 1, end - 1)
        variable = self._variable(i) if self._is_word(i) else None
        return end - i == 1 and (self._at(i).startswith("'") or
                                 variable is not None and variable.type in ("char", "const char"))

    def _argument(self, i, end, classes=(), reference=False):
        """Tokens i to end as an argument for a generated function, which takes objects
        as pointers and strings as const char *."""
        if end - i == 1 and self._at(i).startswith("'"):
            return "(char)" + self._at(i)  # an int in C
        if self._find(i, end, ("?",)) < end and self._is_char(i, end):
            return "(char)(%s)" % self._run(i, end)
        if reference and classes and self._is_scalar(i, end):
            own = [c for c in classes if self._at(i).startswith(c + "_")]
            return self._temporary((own or sorted(classes))[0], self._run(i, end), i)
        start = i + (self._at(i) == "&" and end - i > 1)
        text, value = self._whole(start, end)
        if value and not value.pointers:
            if value.text:
                return text
            if value.cls == "String" and "String" not in classes:
                self.classes.method(value, "c_str")
                return "String_c_str(%s)" % (value.address or "&" + text)
            address = value.address or "&" + text
            base = self.classes.base(value, classes)
            if base:
                return "%s(%s)" % (base, "" if value.name else address)
            return address
        text = text if start == i else self._run(i, end)
        return "&" + text if reference and start == i and i < end else text

    def _arguments(self, i, end, member=None):
        """The translated argument list in tokens i to end (without the parentheses)."""
        if i >= end:
            return self._gap(i - 1)
        pieces = self._pieces(i, end)
        out = self._gap(i - 1)
        for n, (j, stop) in enumerate(pieces):
            classes, reference = member.parameter(n, len(pieces)) if member else ((), False)
            out += self._argument(j, stop, classes, reference) + self._gap(stop - 1)
            if stop < end:
                out += "," + self._gap(stop)
        return out

    def _variable(self, i):
        """The Declared a name at token i refers to, or None."""
        if not self._is_word(i) or self._at(i - 1) in (".", "->"):
            return None
        found = [d for d in self.declared.get(self._at(i), []) if d.at <= i <= d.end]
        return found[-1] if found and found[-1].at != i else None

    def _value(self, i):
        """The object a variable name stands for."""
        if any(d.at == i for d in self.declared.get(self._at(i), [])):
            return None  # the declaration itself
        variable = self._variable(i)
        return variable.value if variable else self.classes.object(self._at(i))

    def _expression(self, i, end):
        """Translate one expression such as 'x.a(...).b[2]' starting at the word i.
        Returns (text, next token, Value or None)."""
        word, before = self._at(i), self._at(i - 1)
        if before in (".", "->"):
            return word, i + 1, None
        if word == "new" and self.classes.type(self._at(i + 1)):
            cls, after, inner = self.classes.type(self._at(i + 1)), i + 2, ""
            if self._at(after) == "(" and after in self.partner:
                inner = self._arguments(after + 1, self.partner[after], self.classes.constructor(cls))
                after = self.partner[after] + 1
            return "%s_new(%s)" % (cls, inner), after, Value(cls, 1)
        if word == "new" and self._at(i + 1) in _BUILTIN:
            bracket = self._find(i + 1, end, ("[", ";", ",", ")"))
            if self._at(bracket) == "[" and bracket in self.partner:
                return "malloc(sizeof(%s) * (%s))" % (
                    self._run(i + 1, bracket), self._run(bracket + 1, self.partner[bracket])), \
                    self.partner[bracket] + 1, None
        if word == "delete" and self._at(i + 1) == "[":
            stop = self._find(i + 3, end, (";",))
            return "free(%s)" % self._run(i + 3, stop), stop, None
        if word == "delete" and self._is_word(i + 1):
            text, after, value = self._expression(i + 1, end)
            if value and value.pointers == 1:
                return "%s_delete(%s)" % (value.cls, text), after, None
            return word, i + 1, None
        called = self._at(i + 1) == "(" and i + 1 in self.partner
        operand = before in _OPEN or before in ("", ",", "=", "return", "?", ":", "!", "&&", "||",
                                                "+", "-", "*", "/", "%", "<", ">", "==", "!=",
                                                "<=", ">=", "+=", "-=", "*=", "/=", ";", "{", "}")
        if called and operand and word in _BUILTIN and word != "void" and \
                self._at(i + 2) not in ("*", ")") and not self._is_prototype(i + 1):
            # int(x) is a cast
            close = self.partner[i + 1]
            return "((%s)(%s))" % (word, self._run(i + 2, close)), close + 1, None
        if called and operand and self.classes.type(word):
            close, cls = self.partner[i + 1], self.classes.type(word)
            target, self.target = self.target, None
            inner = self._arguments(i + 2, close, self.classes.constructor(cls))
            self.target = target if close + 1 == end else None
            pointer = self._temporary(cls, inner, i)
            self.target = target
            return self._chain("(*%s)" % pointer, close + 1, end, Value(cls, 0, address=pointer))
        if word in _CASTS and self._at(i + 1) == "<":
            close = self._find(i + 2, end, (">",))
            if self._at(close + 1) == "(" and close + 1 in self.partner:
                last = self.partner[close + 1]
                return "((%s)(%s))" % (self._run(i + 2, close), self._run(close + 2, last)), \
                    last + 1, None
        variable = self._variable(i)
        if called and not variable and not self.file_scope[i]:
            found = self._own_call(i, end) if self.classes.own_functions(self.path, word) else None
            if found:
                return found
        if called and not variable:
            member = self.classes.function(word)
            if member:
                return self._call(member, "", i + 1, end, "")
        value = self._value(i)
        if variable and variable.reference:
            return self._chain("(*%s)" % word, i + 1, end, value)
        if not value:
            return self._constant(i) or word, i + 1, None
        return self._chain(word, i + 1, end, value)

    def _call(self, member, own, i, end, lines):
        """Call member with the argument list at token i, then continue the chain."""
        if member.temporary and self.peeking:
            self.calls[i] = member.function
        if member.counts and len(self._pieces(i + 1, self.partner[i])) not in member.counts:
            self.missing = True
        target, self.target = self.target, None
        inner = self._arguments(i + 1, self.partner[i], member)
        self.target = target
        comma = ", " if own and self.partner[i] > i + 1 else ""
        expr = "%s%s(%s%s%s)" % (member.function, lines, own, comma, inner)
        value = member.result
        if member.dereference:
            if value:
                value = Value(value.cls, value.pointers, address=expr)
            expr = "(*%s)" % expr
        return self._chain(expr, self.partner[i] + 1, end, value)

    def _chain(self, expr, i, end, value):
        """Follow '.x', '->x(...)' and '[...]' after an expression."""
        while value and i < end:
            op = self._at(i)
            if op == "[" and value.pointers and i in self.partner:
                close = self.partner[i]
                expr += self._gap(i - 1) + "[" + self._gap(i) + self._run(i + 1, close) + \
                    self._gap(close - 1) + "]"
                i, value = close + 1, Value(value.cls, value.pointers - 1)
                continue
            if (op, value.pointers) not in ((".", 0), ("->", 1)) or not self._is_word(i + 1):
                break
            name = self._at(i + 1)
            called = self._at(i + 2) == "(" and i + 2 in self.partner
            member = (self.classes.method if called else self.classes.field)(value, name)
            if member is None:
                self.missing = self.missing or not self.classes.has_field(value.cls, name)
                return expr, i, None
            lines = re.sub(r"[^\n\\]|\\(?!\n)", "", self._gap(i - 1) + self._gap(i))
            if value.name:
                own = ""
            elif value.text:
                own = self._temporary("String", expr, i)
            else:
                own = expr if value.pointers else value.address or "&" + expr
            if called:
                return self._call(member, own, i + 2, end, lines)
            if self._at(i + 2) == "=" and member.setter:
                stop = self._find(i + 3, end, (";", ",", ")"))
                return "%s%s(%s%s%s)" % (member.setter, lines, own, ", " if own else "",
                                         self._argument(i + 3, stop)), stop, None
            if self._at(i + 2) in ("++", "--", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^="):
                self.missing = True  # C only has functions reading and writing the field
            expr, i, value = "%s%s(%s)" % (member.function, lines, own), i + 2, member.result
            if member.dereference:
                if value:
                    value = Value(value.cls, value.pointers, address=expr)
                expr = "(*%s)" % expr
        return expr, i, value
