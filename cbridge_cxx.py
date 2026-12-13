"""C++ object syntax in C files, translated to calls of the generated C functions.

    DHT dht(2, DHT11);            defined on the C++ side
    dht.begin();                  dht_begin();
    DateTime now = rtc.now();     a local object, copied and destroyed like in C++
    now.year()                    DateTime_year(&now)

This works on tokens and knows the classes from the C++ headers, but it is not a C++
compiler: it follows expressions that start at a variable, class or function it knows
and leaves everything else exactly as it was. Line numbers never change.
"""

import re

_TOKEN = re.compile(r"""
    (?P<skip>  //(?:\\\n|[^\n])* | /\*.*?\*/ | \s+ | \\\n
             | ^[ \t]*\#[ \t]*include[^\n]* )
  | (?P<text>  "(?:\\.|[^"\\\n])*" | '(?:\\.|[^'\\\n])*' )
  | (?P<number> \.?\d(?:[eEpP][+-]|[\w.])* )
  | (?P<word>  [A-Za-z_]\w* )
  | (?P<op>    -> | :: | \.\.\. | [=!<>+\-*/%&|^]= | && | \|\| | \+\+ | -- | . )
""", re.S | re.M | re.X)
_DIRECTIVE = re.compile(r"^[ \t]*#(?:\\\n|[^\n])*", re.M)
_OPEN, _CLOSE = {"(": ")", "[": "]", "{": "}"}, {")", "]", "}"}
_BUILTIN = {"void", "char", "short", "int", "long", "float", "double", "signed", "unsigned",
            "bool", "_Bool"}
_SCOPED = re.compile(r"\b[A-Za-z_]\w*(?:::[A-Za-z_]\w*)+")
_LITERAL = re.compile(_TOKEN.pattern, _TOKEN.flags)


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
    parameter(i): ({classes}, True if C++ takes a reference) for argument i.
    """

    def __init__(self, function, result=None, dereference=False, setter=None,
                 parameter=lambda i, count: (set(), False)):
        self.function, self.result, self.dereference = function, result, dereference
        self.setter, self.parameter = setter, parameter


class Translator:
    """classes supplies the C++ knowledge, see Bridge in cbridge_core.py."""

    def __init__(self, classes, path):
        self.classes, self.path = classes, path

    def translate(self, text):
        self.scoped = {}
        text = self._join_scopes(text)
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
        if not self.tokens:
            return text
        self._match_brackets()
        self.declared = {}
        self._declarations()
        return (text[:self.tokens[0][1]] + self._run(0, len(self.tokens)) +
                text[self.tokens[-1][2]:])

    def _join_scopes(self, text):
        """Color::Red -> Color_Red, the name it has in C."""
        def join(match):
            name = re.sub(r"^arduino_", "", match.group(0).replace("::", "_"))
            self.scoped[name] = match.group(0)
            return name
        out, last = [], 0
        for match in _LITERAL.finditer(text):
            if match.lastgroup in ("skip", "text"):
                out += [_SCOPED.sub(join, text[last:match.start()]), match.group(0)]
                last = match.end()
        # spaces are 'skip' tokens, so scoped names never span two pieces
        return "".join(out) + _SCOPED.sub(join, text[last:])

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
        for i, (token, _, _, kind) in enumerate(self.tokens):
            closes = kind == "op" and token in _CLOSE and stack and \
                _OPEN[self.tokens[stack[-1]][0]] == token
            if closes:
                start = stack.pop()
                self.partner[start], self.partner[i] = i, start
            self.file_scope.append(not any(
                self.tokens[s][0] != "{" or self._at(s - 1) != '"C"' for s in stack))
            if kind == "op" and token in _OPEN:
                stack.append(i)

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
        return self.text.count("\n", 0, self.tokens[i][1]) + 1

    def _find(self, i, end, stops):
        """First of the stop tokens from i on that is not inside brackets."""
        while i < end and self._at(i) not in stops:
            i = self.partner.get(i, i) + 1 if self._at(i) in _OPEN else i + 1
        return min(i, end)

    def _starts_statement(self, i):
        if i == 0 or self._at(i - 1) in (";", "{", "}", ":"):
            return True
        return self.directive[i - 1] is not None and self.directive[i - 1] != self.directive[i]

    def _warn(self, i, message):
        self.classes.problem("%s:%d: %s" % (self.path, self._line(i), message))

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
        """Fill declared: {name: [(token index, Value or None)]} of variables and parameters."""
        i = 0
        while i < len(self.tokens):
            if not self._is_word(i) or self._at(i - 1) in (".", "->"):
                i += 1
                continue
            word, start = self._at(i), i
            if word in ("struct", "union", "enum") and self._is_word(i + 1):
                i += 1
                cls, known = self.classes.type(self._at(i)), True
            else:
                cls = self.classes.type(word)
                known = cls is not None or word in _BUILTIN or self.classes.is_type(word)
            i += 1
            if known:
                self._declarators(i, cls, self._at(start - 1) == "extern")

    def _declarators(self, i, cls, external):
        """Read '*a, b[4] = {...}, *c' starting at token i."""
        while True:
            pointers = dims = 0
            while self._at(i) in ("*", "const", "volatile"):
                pointers += self._at(i) == "*"
                i += 1
            if not self._is_word(i) or self._at(i + 1) not in ("[", "=", ",", ";", ")", "(", ":"):
                return
            name = i
            i += 1
            if self._at(i) == "(":
                if i not in self.partner:
                    return
                if not cls or pointers or self._is_prototype(i):
                    if cls and not pointers:
                        self._by_value(name, cls)
                    return
                i = self.partner[i] + 1
            while self._at(i) == "[" and i in self.partner:
                dims += 1
                i = self.partner[i] + 1
            whole = cls and not pointers
            if whole and self._at(i) == ")" or whole and self._at(i) == "," and \
                    not self.file_scope[name] and self._in_parameters(name):
                self._by_value(name, cls)
            # C++ defines the objects at file scope, with functions of their own
            if not (whole and not dims and not external and self.file_scope[name] and
                    self.classes.is_object_class(cls)):
                self.declared.setdefault(self._at(name), []).append(
                    (name, Value(cls, pointers + dims) if cls else None))
            if whole and (dims or not self.file_scope[name]):
                self.classes.needs_size(cls)
            if self._at(i) == "=":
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

    def _by_value(self, i, cls):
        self.classes.needs_size(cls)
        if self.classes.owns_resources(cls):
            self._warn(i, "a C function cannot take or return a %s by value, use a pointer" % cls)

    def _definition(self, i, end):
        """Translate 'DHT dht(2, DHT11);' at token i. Returns (text, next token) or None."""
        start = i
        while self._at(i) in ("static", "const"):
            i += 1
        if not self._is_word(i) or not self._is_word(i + 1):
            return None
        cls = self.classes.type(self._at(i))
        if cls is None:
            return None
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
            elif self._at(k) == "=":
                after = self._find(k, stop, (",",))
                if self._at(k + 1) == "{":
                    return None
                if self.classes.type(self._at(k + 1)) == cls and \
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
                self.classes.define(self._at(name), cls, self._cpp(*dims),
                                    self._cpp(*(arguments or initial or (0, 0))))
            return self._newlines(start, stop + 1), stop + 1
        if self._at(start) == "static" or any(a != b for _, (a, b), _, _ in parts):
            self._warn(i, "move '%s' out of the function; %s objects inside functions are not "
                       "supported in C" % (self._at(parts[0][0]), "static" if self._at(
                           start) == "static" else "arrays of"))
            return None
        out = []
        for name, _, arguments, initial in parts:
            word = self._at(name)
            text = self._initialize(cls, "&" + word, arguments, initial)
            if plain:
                text = self._plain(cls, arguments, initial)
                out.append(word + (" = " + text if text else ""))
            else:
                out.append("%s __attribute__((cleanup(%s_cbridge_end))), *cbridge_%s "
                           "__attribute__((unused)) = %s" % (word, cls, word, text))
        text = "%s %s;" % (cls, ", ".join(out))
        missing = self._newlines(start, stop + 1).count("\n") - text.count("\n")
        return text + "\n" * missing, stop + 1

    def _initialize(self, cls, address, arguments, initial):
        """Constructor call for the object at address."""
        if initial:
            text, value = self._whole(*initial)
            if value and value.cls == cls and not value.pointers and not value.text:
                return "%s_cbridge_copy(%s, %s)" % (cls, address, value.address or "&" + text)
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
        out = []
        while i < end:
            result = None
            if self._is_word(i):
                if self._starts_statement(i):
                    result = self._statement(i, end)
                if result is None:
                    text, after, value = self._expression(i, end)
                    result = self._use(i, end, text, after, value)
                text, after = result
                if text.startswith("(*") and self._at(after) == ";" and self._is_alone(i):
                    result = text[2:-1], after  # the result is not used
            text, after = result or (self._at(i), i + 1)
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
        earlier = [at for at, _ in self.declared.get(self._at(i), []) if at <= i]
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
        definition = self._definition(i, end)
        if definition or not self._is_template_call(i, end):
            return definition
        stop = self._find(i, end, (";",))
        for j in range(i, stop):
            if self._is_word(j) and self._at(j - 1) not in (".", "->") and any(
                    at < j and not self.file_scope[at] for at, _ in self.declared.get(self._at(j), [])):
                self._warn(j, "'%s' is a local variable; calls with <...> can only use global ones"
                           % self._at(j))
        name = self.classes.run_in_cpp(self._cpp(i, stop))
        return name + self._newlines(i, stop) + "()", stop

    def _is_template_call(self, i, end):
        """obj.method<...>(...)"""
        if self._at(i + 1) not in (".", "->") or self._at(i + 3) != "<" or \
                not self._value(i):
            return False
        j = self._find(i + 4, end, (">", ";", "&&", "||", "="))
        return self._at(j) == ">" and self._at(j + 1) == "("

    def _use(self, i, end, text, after, value):
        """An expression on its own: assignments, comparisons and tests of objects."""
        if not value or value.pointers:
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
                right = "%s_cbridge_temp(%s)" % (cls, self._argument(after + 1, stop))
            return "%s_cbridge_assign(%s, %s)" % (cls, address, right), stop
        if after < end and cls == "String" and op in ("==", "!=", "+="):
            stop = self._find(after + 1, end, (";", ",", ")", "&&", "||", "?", ":"))
            function = "concat" if op == "+=" else "equals"
            if value.text:
                address = "String_cbridge_temp(%s)" % text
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
        if i < end and self._is_word(i):
            text, after, value = self._expression(i, end)
            if after == end:
                return text, value
        return self._run(i, end), None

    def _argument(self, i, end, classes=(), reference=False):
        """Tokens i to end as an argument for a generated function, which takes objects
        as pointers and strings as const char *."""
        if end - i == 1 and self._at(i).startswith("'"):
            return "(char)" + self._at(i)  # an int in C
        if reference and classes and self._is_scalar(i, end):
            own = [c for c in classes if self._at(i).startswith(c + "_")]
            return "%s_cbridge_temp(%s)" % ((own or sorted(classes))[0], self._run(i, end))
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
        pieces, j = [], i
        while True:
            stop = self._find(j, end, (",",))
            pieces.append((j, stop))
            if stop >= end:
                break
            j = stop + 1
        out = self._gap(i - 1)
        for n, (j, stop) in enumerate(pieces):
            classes, reference = member.parameter(n, len(pieces)) if member else ((), False)
            out += self._argument(j, stop, classes, reference) + self._gap(stop - 1)
            if stop < end:
                out += "," + self._gap(stop)
        return out

    def _value(self, i):
        """The object a variable name stands for."""
        name = self._at(i)
        earlier = [value for at, value in self.declared.get(name, []) if at <= i]
        if earlier:
            if any(at == i for at, _ in self.declared[name]):
                return None  # the declaration itself
            return earlier[-1]
        return self.classes.object(name)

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
            pointer = "%s_cbridge_temp(%s)" % (cls, self._arguments(
                i + 2, close, self.classes.constructor(cls)))
            return self._chain("(*%s)" % pointer, close + 1, end, Value(cls, 0, address=pointer))
        if called and not self.declared.get(word):
            member = self.classes.function(word)
            if member:
                return self._call(member, "", i + 1, end, "")
        value = self._value(i)
        if not value:
            return self._constant(i) or word, i + 1, None
        return self._chain(word, i + 1, end, value)

    def _call(self, member, own, i, end, lines):
        """Call member with the argument list at token i, then continue the chain."""
        inner = self._arguments(i + 1, self.partner[i], member)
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
                return expr, i, None
            lines = re.sub(r"[^\n\\]|\\(?!\n)", "", self._gap(i - 1) + self._gap(i))
            if value.name:
                own = ""
            elif value.text:
                own = "String_cbridge_temp(%s)" % expr
            else:
                own = expr if value.pointers else value.address or "&" + expr
            if called:
                return self._call(member, own, i + 2, end, lines)
            if self._at(i + 2) == "=" and member.setter:
                stop = self._find(i + 3, end, (";", ",", ")"))
                return "%s%s(%s%s%s)" % (member.setter, lines, own, ", " if own else "",
                                         self._argument(i + 3, stop)), stop, None
            expr, i, value = "%s%s(%s)" % (member.function, lines, own), i + 2, member.result
            if member.dereference:
                if value:
                    value = Value(value.cls, value.pointers, address=expr)
                expr = "(*%s)" % expr
        return expr, i, value
