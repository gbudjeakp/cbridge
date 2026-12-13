"""cbridge core: expose C++ APIs to C.

libclang parses the project's C++ headers; this module generates
  cbridge.h    C declarations for the C++ things the project's C code uses
  cbridge.cpp  extern "C" functions forwarding to the real C++ API

Generation is driven by the C sources: an object, class, function, constant or
macro is exposed when the C code mentions it. C++ object syntax in the C files is
translated to calls of the generated functions by cbridge_cxx.py.
"""

import ctypes
import os
import re
import shlex
from collections import OrderedDict

import clang.cindex as ci
from clang.cindex import AccessSpecifier, CursorKind as CK, TypeKind as TK

from cbridge_cxx import Member, Translator, Value
from cbridge_lower import Lowered
from cbridge_scan import Sources, split_args, strip_code, strip_comments

PROBE_FILE = "cbridge_probe.cpp"
MAX_DISPATCH_ARGS = 16
MAX_PASSES = 30
STUB_DIR = os.path.abspath("cbridge_stub")

INTEGERS = {
    TK.BOOL, TK.CHAR_U, TK.UCHAR, TK.CHAR_S, TK.SCHAR, TK.USHORT, TK.UINT,
    TK.ULONG, TK.ULONGLONG, TK.SHORT, TK.INT, TK.LONG, TK.LONGLONG, TK.WCHAR,
}
ARITHMETIC = INTEGERS | {TK.FLOAT, TK.DOUBLE, TK.LONGDOUBLE}
RECORDS = (CK.CLASS_DECL, CK.STRUCT_DECL, CK.UNION_DECL)
REFERENCES = (TK.LVALUEREFERENCE, TK.RVALUEREFERENCE)
FUNCTIONS = (TK.FUNCTIONPROTO, TK.FUNCTIONNOPROTO)

# For each C argument type: which overloads to try, best first.
_SIGNED = ["int", "long", "long long", "short", "signed char", "unsigned int", "unsigned long",
           "unsigned long long", "unsigned short", "unsigned char", "char", "bool"]
_UNSIGNED = ["unsigned int", "unsigned long", "unsigned long long", "int", "long", "long long",
             "unsigned short", "unsigned char", "short", "signed char", "char", "bool"]
_FLOATING = ["double", "float", "long double"]
C_ARITHMETIC = OrderedDict(
    [(t, ["int"] + _SIGNED + _FLOATING) for t in
     ("bool", "char", "signed char", "unsigned char", "short", "unsigned short", "int")] +
    [(t, ["long", "long long"] + _SIGNED + _FLOATING) for t in ("long", "long long")] +
    [(t, _UNSIGNED + _FLOATING) for t in ("unsigned int", "unsigned long", "unsigned long long")] +
    [(t, _FLOATING + _SIGNED) for t in ("float", "double", "long double")])
C_ARITHMETIC["long long"] = ["long long"] + _SIGNED + _FLOATING
C_ARITHMETIC["unsigned long"] = ["unsigned long", "unsigned long long"] + _UNSIGNED + _FLOATING
C_ARITHMETIC["unsigned long long"] = ["unsigned long long"] + _UNSIGNED + _FLOATING

CPP_HELPERS = """\
// Objects returned by value live here until the same function is called again.
struct cbridge_place {};
inline void *operator new(size_t, void *p, cbridge_place) { return p; }
inline void operator delete(void *, void *, cbridge_place) {}
template <int Id, class T> static T *cbridge_keep(T &&value) {
    alignas(T) static unsigned char slot[sizeof(T)];
    static bool live = false;
    T *p = reinterpret_cast<T *>(slot);
    if (live) p->~T();
    live = true;
    return new (slot, cbridge_place()) T(static_cast<T &&>(value));
}
template <class T> static void cbridge_destroy(T *p) { p->~T(); }
// Temporary objects and arrays of objects of C functions.
template <class T> using cbridge_type = T;
template <class T> struct cbridge_slot { unsigned char live; alignas(T) unsigned char value[sizeof(T)]; };
template <class T> static T *cbridge_use(cbridge_slot<T> *slot, bool live) {
    T *p = reinterpret_cast<T *>(slot->value);
    if (slot->live) p->~T();
    slot->live = live;
    return p;
}
template <class T> struct cbridge_result {
    cbridge_slot<T> slot;
    cbridge_result() { slot.live = false; }
    ~cbridge_result() { cbridge_use<T>(&slot, false); }
    T *place() { return cbridge_use<T>(&slot, true); }
};
extern "C" { typedef struct { void *first; size_t count; } cbridge_array; }
template <class T> static cbridge_array cbridge_make_all(T *first, size_t from, size_t count) {
    for (size_t i = from; i < count; i++) new ((void *)(first + i), cbridge_place()) T();
    return cbridge_array{first, count};
}
template <class T> static void cbridge_end_all(cbridge_array *a) {
    for (size_t i = a->count; i-- > 0;) static_cast<T *>(a->first)[i].~T();
}
template <class P> static int cbridge_vprintf(P &out, const char *format, va_list args) {
    va_list copy;
    va_copy(copy, args);
    int n = vsnprintf(nullptr, 0, format, copy);
    va_end(copy);
    if (n <= 0) return n;
    char *text = static_cast<char *>(malloc(n + 1));
    if (!text) return -1;
    vsnprintf(text, n + 1, format, args);
    out.write(reinterpret_cast<const uint8_t *>(text), static_cast<size_t>(n));
    free(text);
    return n;
}
"""


class Unsupported(Exception):
    pass


def canonical_record(t):
    """The definition cursor behind a class type, or None."""
    decl = t.get_canonical().get_declaration()
    if decl.kind not in RECORDS:
        return None
    return decl.get_definition() or decl


def is_anonymous(spelling):
    return "(anonymous" in spelling or "(unnamed" in spelling or "(lambda" in spelling


def sanitize(spelling):
    s = re.sub(r"\bconst ", "c_", spelling).replace("*", "p").replace(" ", "_")
    return re.sub(r"[^A-Za-z0-9_]", "", s)


def record_name(spelling):
    """'arduino::Print' -> 'Print', 'Ring<int, 4>' -> 'Ring_int_4'."""
    s = re.sub(r"\b(?:const|volatile|struct|class|union) ", "", spelling)
    s = re.sub(r"^arduino::", "", s)
    return re.sub(r"[^A-Za-z0-9]+", "_", s).strip("_") if re.search(r"\W", s) else s


class Mapped:
    """How one C++ type crosses the border.

    c: C spelling; cpp: spelling in the generated C++ signature (same ABI);
    arg: format turning the C argument into the C++ one; ret: the reverse.
    """

    def __init__(self, c, cpp=None, arg="{}", ret="{}", converted=False):
        self.c, self.cpp, self.arg, self.ret = c, cpp or c, arg, ret
        self.converted = converted  # not the natural C type (loses against exact overloads)
        self.reference = False      # C takes or returns a pointer where C++ has the thing itself
        self.text = False           # a String, seen by C as const char *

    def marked(self, **flags):
        vars(self).update(flags)
        return self


class TypeMapper:
    def __init__(self, c_types=frozenset(), opaque=frozenset()):
        self.c_types = c_types    # {name: C spelling} already visible to C
        self.opaque = opaque      # records whose fields must stay hidden
        self.typedefs = OrderedDict()  # key -> (name, C line, C++ line)
        self.function_names = {}       # C declaration -> name of the first typedef for it
        self.records = OrderedDict()   # C name -> definition cursor
        self.bodies = {}               # C name -> struct body or None
        self.order = []                # records in definition order
        self.keep_ids = 0

    # -- typedefs ---------------------------------------------------------
    def _typedef(self, key, prefix, c_decl, cpp_type):
        if key not in self.typedefs:
            name = "cbridge_%s%d" % (prefix, len(self.typedefs))
            self.typedefs[key] = (name, "typedef %s;" % c_decl.format(name),
                                  "using %s = %s;" % (name, cpp_type))
        return self.typedefs[key][0]

    def function(self, fn, cpp_type):
        """fn: function type; returns the Mapped pointer to it."""
        def slot(t):
            ct = t.get_canonical()
            if ct.kind == TK.RECORD or is_anonymous(ct.spelling):
                raise Unsupported("callback passing '%s' by value" % t.spelling)
            if ct.kind == TK.ENUM:
                return self._enum_base(ct)
            if ct.kind in REFERENCES:
                return self.pointer(ct.get_pointee())
            return self.value(ct).c
        ret = slot(fn.get_result())
        args = [] if fn.kind == TK.FUNCTIONNOPROTO else [slot(a) for a in fn.argument_types()]
        if fn.kind == TK.FUNCTIONPROTO and fn.is_function_variadic():
            args.append("...")
        c_decl = "%s (*{})(%s)" % (ret, ", ".join(args) or "void")
        name = self._typedef(("fn", cpp_type), "fn", c_decl, cpp_type)
        # different C++ types can be the same one in C
        return Mapped(self.function_names.setdefault(c_decl, name), name)

    @staticmethod
    def _enum_base(ct):
        return ct.get_declaration().enum_type.get_canonical().spelling

    # -- records ----------------------------------------------------------
    def record(self, t):
        """C name of a class type; registers it for declaration."""
        ct = t.get_canonical()
        spelling = re.sub(r"\b(?:const|volatile) ", "", ct.spelling)
        if is_anonymous(spelling):
            raise Unsupported("unnamed type '%s'" % t.spelling)
        if spelling.startswith("std::") or spelling.startswith("__gnu"):
            raise Unsupported("standard library type '%s'" % t.spelling)
        decl = ct.get_declaration()
        if decl.access_specifier in (AccessSpecifier.PRIVATE, AccessSpecifier.PROTECTED):
            raise Unsupported("private type '%s'" % t.spelling)
        if spelling in self.c_types:
            return self.c_types[spelling]
        name = record_name(spelling)
        if name not in self.records:
            self.records[name] = canonical_record(ct)
            self.bodies[name] = self._mirror(name)
            self.order.append(name)
        return name

    def _mirror(self, name):
        """C struct body with the same layout as a plain C++ struct, else None."""
        decl = self.records[name]
        if name in self.opaque or not decl.is_definition():
            return None
        try:
            return self._body(decl, 1)
        except Unsupported:
            return None

    def _body(self, decl, depth):
        pad, lines, packed = "    " * depth, [], ""
        children = list(decl.get_children())
        field_types = [f.type.get_canonical().get_declaration() for f in children
                       if f.kind == CK.FIELD_DECL]
        for c in children:
            if c.kind == CK.CXX_BASE_SPECIFIER:
                raise Unsupported("base class")
            if c.kind in (CK.CXX_METHOD, CK.DESTRUCTOR) and c.is_virtual_method():
                raise Unsupported("virtual")
            if c.kind == CK.DESTRUCTOR and not c.is_default_method():
                raise Unsupported("destructor")  # C would not run it
            if c.kind == CK.PACKED_ATTR:
                packed = " __attribute__((packed))"
            if c.kind in (CK.STRUCT_DECL, CK.UNION_DECL) and c.is_anonymous() and \
                    c not in field_types:
                body, attr = self._body(c, depth + 1)
                lines.append("%s%s {\n%s\n%s}%s;" % (
                    pad, "union" if c.kind == CK.UNION_DECL else "struct", body, pad, attr))
            elif c.kind == CK.FIELD_DECL:
                if c.access_specifier != AccessSpecifier.PUBLIC:
                    raise Unsupported("private field")
                bits = ":%d" % c.get_bitfield_width() if c.is_bitfield() else ""
                lines.append("%s%s%s;" % (pad, self._field(c, depth), bits))
        if not lines:
            raise Unsupported("no fields")
        return "\n".join(lines), packed

    def _field(self, cursor, depth):
        t, dims = cursor.type.get_canonical(), ""
        while t.kind == TK.CONSTANTARRAY:
            dims += "[%d]" % t.element_count
            t = t.element_type.get_canonical()
        const = "const " if t.is_const_qualified() else ""
        if t.kind in ARITHMETIC:
            c = t.spelling
        elif t.kind == TK.ENUM:
            c = const + self._enum_base(t)
        elif t.kind == TK.POINTER:
            c = self.value(t).c
        elif t.kind == TK.RECORD:
            decl = canonical_record(t)
            if is_anonymous(t.spelling):
                body, attr = self._body(decl, depth + 1)
                c = "%s {\n%s\n%s}%s" % ("union" if decl.kind == CK.UNION_DECL else "struct",
                                         body, "    " * depth, attr)
            else:
                c = const + self.record(t)
                if self.bodies.get(c.replace("const ", ""), "visible") is None:
                    raise Unsupported("opaque field")
        else:
            raise Unsupported("field type '%s'" % t.spelling)
        return "%s %s%s" % (c, cursor.spelling, dims)

    # -- values -----------------------------------------------------------
    def pointer(self, pointee):
        """C spelling of a pointer to pointee."""
        ct = pointee.get_canonical()
        const = "const " if ct.is_const_qualified() else ""
        if ct.kind == TK.VOID or ct.kind in ARITHMETIC:
            return "%s *" % ct.spelling
        if ct.kind == TK.ENUM:
            return "%s%s *" % (const, self._enum_base(ct))
        if ct.kind == TK.RECORD:
            return "%s%s *" % (const, self.record(ct))
        if ct.kind == TK.POINTER and ct.get_pointee().kind not in FUNCTIONS:
            return "%s%s*" % (self.pointer(ct.get_pointee()), "const " if const else "")
        raise Unsupported("unsupported pointer to '%s'" % pointee.spelling)

    def _array(self, written, ct):
        """Array parameters decay: 'const uint32_t frames[][4]' is a pointer to rows."""
        inner = ct.element_type.get_canonical()
        if inner.kind != TK.CONSTANTARRAY:
            return Mapped(self.pointer(ct.element_type),
                          "%s *" % ct.element_type.get_canonical().spelling)
        base = inner.element_type.get_canonical()
        if base.kind not in ARITHMETIC:
            raise Unsupported("unsupported array '%s'" % written.spelling)
        spelling = base.spelling
        # canonical array types can lose their const, so read it from the written type
        if re.search(r"\bconst\b", written.spelling.split("[")[0]) and "const" not in spelling:
            spelling = "const " + spelling
        return Mapped(self._typedef(
            ("arr", spelling, inner.element_count), "arr",
            "%s (*{})[%d]" % (spelling, inner.element_count),
            "%s (*)[%d]" % (spelling, inner.element_count)))

    @staticmethod
    def _std_function(ct):
        """The function type inside std::function<...>, or None."""
        if ct.kind == TK.RECORD and re.match(r"(const )?std::(__\w+::)?function<", ct.spelling):
            return ct.get_template_argument_type(0)
        return None

    @staticmethod
    def is_string(ct):
        return record_name(ct.spelling) == "String" and ct.kind == TK.RECORD

    def value(self, t):
        """Map a parameter type."""
        ct = t.get_canonical()
        kind = ct.kind
        if kind == TK.VOID:
            return Mapped("void")
        if kind in ARITHMETIC:
            return Mapped(re.sub(r"\b(?:const|volatile) ", "", ct.spelling))
        if kind == TK.ENUM:
            return Mapped("int", arg="(%s){}" % ct.spelling, ret="(int)({})", converted=True)
        if kind in (TK.CONSTANTARRAY, TK.INCOMPLETEARRAY):
            return self._array(t, ct)
        if kind in REFERENCES:
            return self._reference(ct, kind)
        if kind == TK.RECORD:
            fn = self._std_function(ct)
            if fn is not None:
                return self.function(fn, "%s *" % fn.get_canonical().spelling
                                     if "(*" in fn.spelling else
                                     "cbridge_ptr<%s>" % fn.get_canonical().spelling)
            if self.is_string(ct):
                return Mapped("const char *", arg="String({})", converted=True)
            return Mapped("const %s *" % self.record(ct), "const %s *" % ct.spelling,
                          "*{}").marked(reference=True)
        if kind == TK.POINTER:
            pointee = ct.get_pointee()
            if pointee.get_canonical().kind in FUNCTIONS:
                return self.function(pointee.get_canonical(), ct.spelling)
            if pointee.get_canonical().kind == TK.CONSTANTARRAY:
                inner = pointee.get_canonical()
                if inner.element_type.get_canonical().kind in ARITHMETIC:
                    base = inner.element_type.get_canonical().spelling
                    return Mapped(self._typedef(
                        ("arr", base, inner.element_count), "arr",
                        "%s (*{})[%d]" % (base, inner.element_count), ct.spelling))
            return Mapped(self.pointer(pointee), re.sub(r"\*(const|volatile)$", "*", ct.spelling))
        raise Unsupported("unsupported type '%s'" % t.spelling)

    def from_text(self, t):
        """C++ turns "/" into a Uri where a function wants one; offer the same in C."""
        ct = t.get_canonical()
        if ct.kind in REFERENCES:
            ct = ct.get_pointee().get_canonical()
            if not ct.is_const_qualified():
                return None
        if ct.kind != TK.RECORD or self.is_string(ct) or self._std_function(ct) is not None:
            return None
        for c in canonical_record(ct).get_children():
            if c.kind != CK.CONSTRUCTOR or c.access_specifier != AccessSpecifier.PUBLIC or \
                    not c.is_converting_constructor():
                continue
            args = [a.type.get_canonical() for a in c.get_arguments()]
            if not args or len(args) - default_arg_count(c) > 1:
                continue
            first = args[0].get_pointee() if args[0].kind in REFERENCES else args[0]
            if first.spelling == "const char *" or self.is_string(first.get_canonical()):
                name = re.sub(r"\bconst ", "", ct.spelling)
                return Mapped("const char *", arg="%s({})" % name, converted=True)
        return None

    def _reference(self, ct, kind):
        target = ct.get_pointee()
        tct = target.get_canonical()
        movable = kind == TK.RVALUEREFERENCE
        if tct.kind == TK.RECORD:
            if self._std_function(tct) is not None:
                return self.value(tct)
            if self.is_string(tct) and (tct.is_const_qualified() or movable):
                return self.value(tct)
            deref = "static_cast<%s &&>(*{})" % tct.spelling if movable else "*{}"
            return Mapped(self.pointer(target), "%s *" % tct.spelling, deref).marked(reference=True)
        if movable or tct.is_const_qualified():
            return self.value(tct)
        if tct.kind in FUNCTIONS or tct.kind in (TK.CONSTANTARRAY, TK.INCOMPLETEARRAY):
            raise Unsupported("unsupported reference '%s'" % ct.spelling)
        return Mapped(self.pointer(target), "%s *" % tct.spelling, "*{}").marked(reference=True)

    def result(self, t):
        """Map a return type."""
        ct = t.get_canonical()
        if ct.kind in REFERENCES:
            target = ct.get_pointee()
            tct = target.get_canonical()
            if self.is_string(tct):
                return Mapped("const char *", ret="({}).c_str()").marked(text=True)
            if tct.is_const_qualified() and (tct.kind in ARITHMETIC or tct.kind == TK.ENUM):
                return self.value(tct)
            return Mapped(self.pointer(target), "%s *" % tct.spelling,
                          ret="&({})").marked(reference=True)
        if ct.kind == TK.RECORD:
            if self._std_function(ct) is not None:
                raise Unsupported("returns '%s'" % t.spelling)
            self.keep_ids += 1
            keep = "cbridge_keep<%d>({})" % self.keep_ids
            if self.is_string(ct):
                return Mapped("const char *", ret=keep + "->c_str()").marked(text=True)
            return Mapped("%s *" % self.record(ct), "%s *" % ct.spelling,
                          ret=keep).marked(reference=True)
        return self.value(t)

    def record_lines(self):
        lines = []
        for name in self.records:
            tag = "union" if self.records[name].kind == CK.UNION_DECL else "struct"
            lines.append("typedef %s %s %s;" % (tag, name, name))
        return lines

    def body_lines(self):
        lines = []
        for name in self.order:
            if self.bodies[name]:
                tag = "union" if self.records[name].kind == CK.UNION_DECL else "struct"
                body, attr = self.bodies[name]
                lines.append("%s %s {\n%s\n}%s;" % (tag, name, body, attr))
        return lines


class Method:
    """A C++ function signature independent of where it was found."""

    def __init__(self, name, params, defaults, result, owner=None, static=False,
                 variadic=False, cursor=None):
        self.name, self.params, self.defaults, self.result = name, params, defaults, result
        self.owner, self.static, self.variadic, self.cursor = owner, static, variadic, cursor

    @classmethod
    def from_cursor(cls, c, owner=None):
        args = list(c.get_arguments())
        return cls(c.spelling, [a.type for a in args], default_arg_count(c), c.result_type, owner,
                   c.is_static_method(),
                   c.type.kind == TK.FUNCTIONPROTO and c.type.is_function_variadic(), c)


class Variant:
    """One generated C function: a C++ function called with a fixed argument count."""

    def __init__(self, name, params, result, call, self_param=None):
        self.name, self.params, self.result = name, params, result
        self.call = call  # format string with one '{}' for the argument list
        self.self_param = self_param
        self.field = False  # reads or writes a public field
        self.c_name = None

    def all_params(self):
        return ([self.self_param] if self.self_param else []) + self.params

    def signature(self, cpp=False):
        parts = ["%s %s" % (p.cpp if cpp else p.c, "self" if p is self.self_param else "a%d" % i)
                 for i, p in enumerate(self.all_params(), -1 if self.self_param else 0)]
        return "%s %s(%s)" % (self.result.cpp if cpp else self.result.c, self.c_name,
                              ", ".join(parts) or "void")

    def body(self):
        args = ", ".join(p.arg.format("a%d" % i) for i, p in enumerate(self.params))
        expr = self.result.ret.format(self.call.format(args))
        return "%s;" % expr if self.result.c == "void" else "return %s;" % expr


class Call:
    """A generated function for one C++ expression of a C file."""

    def __init__(self, name, code, variables, alone, macros):
        self.name, self.code, self.variables, self.alone = name, code, variables, alone
        self.defines, self.undefines = macros
        self.kind, self.result, self.cls = "value", Mapped("void"), None

    def signature(self, cpp=False):
        result = self.result.cpp if cpp else self.result.c
        parts = ["%s cbridge_out" % result] if self.kind == "object" else []
        parts += ["const void *cbridge_a%d" % i for i in range(len(self.variables))]
        return "%s %s(%s)" % (result, self.name, ", ".join(parts) or "void")

    def definition(self):
        lines = ['extern "C" %s {' % self.signature(cpp=True)]
        lines += ["    auto &%s = *(cbridge_type<%s> *)cbridge_a%d;" % (name, type_, i)
                  for i, (name, type_) in enumerate(self.variables)]
        lines += self.defines
        # a non-void expression must not be returned from a void function
        lines.append("    (void)(%s);" % self.code if self.result.c == "void" else
                     "    return %s;" % self.result.ret.format(self.code))
        return lines + self.undefines + ["}"]


class PrintfVariant(Variant):
    """obj_printf(format, ...) for anything derived from Print."""

    def __init__(self, target, self_param=None):
        Variant.__init__(self, "printf", [Mapped("const char *")], Mapped("int"), "", self_param)
        self.target = target

    def signature(self, cpp=False):
        return Variant.signature(self, cpp)[:-1] + ", ...)"

    def body(self):
        return ("va_list args; va_start(args, a0); int n = cbridge_vprintf(%s, a0, args); "
                "va_end(args); return n;" % self.target)


class Api:
    """All generated functions sharing a prefix (an object or a class)."""

    def __init__(self, prefix, groups):
        self.prefix, self.groups = prefix, groups


def default_arg_count(method):
    count = 0
    for arg in method.get_arguments():
        if any(tok.spelling == "=" for tok in arg.get_tokens()):
            count += 1
        else:
            count = 0
    return count


def expand_response_files(args):
    """libclang's API does not expand @file arguments, so do it here."""
    out = []
    for a in args:
        if a.startswith("@") and os.path.isfile(a[1:]):
            with open(a[1:], "r", encoding="utf-8") as f:
                out += expand_response_files(shlex.split(f.read()))
        else:
            out.append(a)
    return out


def parse_text(name, text, args, unsaved=(), macros=False):
    options = ci.TranslationUnit.PARSE_SKIP_FUNCTION_BODIES
    if macros:
        options |= ci.TranslationUnit.PARSE_DETAILED_PROCESSING_RECORD
    return ci.Index.create().parse(name, args=args, options=options,
                                   unsaved_files=[(name, text)] + list(unsaved))


class _RangeList(ctypes.Structure):
    _fields_ = [("count", ctypes.c_uint), ("ranges", ctypes.POINTER(ci.SourceRange))]


def active_code(sources, args):
    """The sources without the lines that #if/#ifdef exclude for this board."""
    skipped = ci.conf.lib.clang_getSkippedRanges
    skipped.argtypes = [ci.TranslationUnit, ci.c_object_p]
    skipped.restype = ctypes.POINTER(_RangeList)
    texts = {}
    for path, text in sources.texts.items():
        tu = parse_text(path, text, args, macros=True)
        lines = text.split("\n")
        found = skipped(tu, ci.File.from_name(tu, path)).contents
        for i in range(found.count):
            # keep the directives themselves, so the text stays well formed
            for n in range(found.ranges[i].start.line, found.ranges[i].end.line - 1):
                lines[n] = ""
        texts[path] = "\n".join(lines)
    return Sources(texts)


def is_cpp_header(path, text):
    """Does a project header declare C++ things? text: without inactive code."""
    code = re.sub(r"^[ \t]*#(?:\\\n|[^\n])*", "", strip_code(text), flags=re.M)
    return path.endswith(".h") and re.search(
        r"\b(?:class|struct)\s+\w+[^;{}()=]*:\s*(?:public|private|protected|\w+\s*\{)|"
        r"\bclass\s+\w+|\btemplate\s*<|\bnamespace\b|\b(?:public|private|protected)\s*:|"
        r"\bvirtual\b|\boperator\b", code) is not None


def errors(tu):
    return [d for d in tu.diagnostics if d.severity >= ci.Diagnostic.Error]


def c_args(args):
    """The same compiler setup, for parsing C instead of C++."""
    out, skip = [], False
    for a, following in zip(args, args[1:] + [""]):
        if skip:
            skip = False
        elif a == "-isystem" and "c++" in following:
            skip = True
        elif not a.startswith("-std="):
            out.append(a)
    return ["-x", "c", "-std=gnu11"] + out


class Scope:
    """Names the C compiler already sees."""

    def __init__(self, tu):
        self.names, self.types, self.macros, self.functions = set(), {}, set(), set()
        self._visit(tu.cursor)

    def _visit(self, node):
        for c in node.get_children():
            name = c.spelling
            if c.kind == CK.MACRO_DEFINITION:
                self.macros.add(name)
            elif c.kind in RECORDS:
                if not is_anonymous(name) and name:
                    tag = "union" if c.kind == CK.UNION_DECL else "struct"
                    self.types.setdefault(name, "%s %s" % (tag, name))
            elif c.kind == CK.TYPEDEF_DECL:
                self.types[name] = name
            elif c.kind == CK.ENUM_DECL:
                self.names.update(e.spelling for e in c.get_children())
                if name and not is_anonymous(name):
                    self.types.setdefault(name, "enum %s" % name)
            elif c.kind in (CK.FUNCTION_DECL, CK.VAR_DECL):
                self.names.add(name)
                if c.kind == CK.FUNCTION_DECL:
                    self.functions.add(name)
            elif c.kind in (CK.LINKAGE_SPEC, CK.UNEXPOSED_DECL):
                self._visit(c)


class ProjectC:
    """What the project's own C files define."""

    def __init__(self, sources, args, stub_headers, cpp_headers):
        self.names, self.macros, self.constants = set(), {}, {}
        self.types, self.const_variables = set(), set()
        self.variables = {}        # name -> C type of the variables at file scope
        self.function_macros = {}  # name -> '#define' line
        self.type_texts = {}       # name -> (path, offset, definition)
        self.enumerators = set()
        # function bodies are skipped while parsing, so look for the definition in the text
        self.defines_setup = any(re.search(r"\bsetup\s*\([^()]*\)\s*\{", text)
                                 for text in sources.texts.values())
        stub = "#pragma once\n#include <Arduino.h>\n" \
               "#define CBRIDGE(...) struct cbridge_decl\n" \
               "#define CBRIDGE_EXPR(ret, name, params, ...) ret name params\n"
        unsaved = [(os.path.join(STUB_DIR, h), stub) for h in ["cbridge.h"] + stub_headers]
        unsaved += [(path, stub) for path in cpp_headers]
        for path, text in sources.texts.items():
            tu = parse_text(path, text, ["-I", STUB_DIR] + args, unsaved, macros=True)
            for c in tu.cursor.get_children():
                if c.location.file is None or c.location.file.name != path:
                    continue
                self._add(c)
                if (c.kind in RECORDS and c.is_definition() or
                        c.kind in (CK.TYPEDEF_DECL, CK.ENUM_DECL)):
                    self._add_type(c, path, text)

    def _add_type(self, c, path, text):
        """Remember the text of a type, for C++ code that uses it."""
        raw = text.encode("utf-8")
        start, end = c.extent.start.offset, c.extent.end.offset
        found = (path, start, strip_comments(raw[start:end].decode("utf-8", "replace")) + ";")
        names = [c.spelling] if c.spelling and not is_anonymous(c.spelling) else []
        if c.kind == CK.ENUM_DECL:
            names += [e.spelling for e in c.get_children()]
        for name in names:  # 'typedef struct P { } P' comes after its struct
            self.type_texts[name] = found

    def _add(self, c):
        name = c.spelling
        if c.kind == CK.MACRO_DEFINITION:
            tokens = list(c.get_tokens())
            self.names.add(name)
            function_like = (len(tokens) > 1 and tokens[1].spelling == "(" and
                             tokens[1].extent.start.offset == tokens[0].extent.end.offset)
            if not function_like and len(tokens) > 1:
                self.macros[name] = " ".join(t.spelling for t in tokens[1:])
            elif function_like:
                words = [t.spelling for t in tokens]
                close = words.index(")")
                self.function_macros[name] = "#define %s%s %s" % (
                    name, "".join(words[1:close + 1]), " ".join(words[close + 1:]))
        elif c.kind in (CK.FUNCTION_DECL, CK.VAR_DECL):
            self.names.add(name)
            ct = c.type.get_canonical()
            if c.kind == CK.VAR_DECL:
                self.variables[name] = re.sub(r"\b_Bool\b", "bool", c.type.spelling)
            if c.kind == CK.VAR_DECL and ct.is_const_qualified() and ct.kind in ARITHMETIC:
                # the tokens of 'b' in 'const int a = 1, b = 2;' start at 'const'
                words = [t.spelling for t in c.get_tokens() if t.kind != ci.TokenKind.COMMENT]
                words = words[words.index(name) + 1:] if name in words else []
                if words[:1] == ["="]:
                    value = split_args(" ".join(w for w in words[1:] if w != ";"))[:1]
                    self.constants[name] = "(%s)" % " ".join(value)
                    self.const_variables.add(name)
        elif c.kind == CK.ENUM_DECL:
            previous = None
            # keep the expressions: they may use C++ constants unknown at this point
            words = [t.spelling for t in c.get_tokens() if t.kind != ci.TokenKind.COMMENT]
            inner = " ".join(words[words.index("{") + 1:-1]) if "{" in words else ""
            for entry in filter(None, split_args(inner)):
                key, _, value = (part.strip() for part in entry.partition("="))
                self.names.add(key)
                value = "(%s)" % value if value else "(%s + 1)" % previous if previous else "0"
                self.constants[key] = previous = value
        elif c.kind == CK.TYPEDEF_DECL or c.kind in RECORDS:
            self.names.add(name)
            self.types.add(name)

    def expand(self, text, seen=(), constants=True):
        """Replace the C files' own macros and constants, so C++ can use the text."""
        def replace(match):
            word = match.group(0)
            if word[0] in "\"'" or word in seen:
                return word
            value = self.macros.get(word, self.constants.get(word) if constants else None)
            return word if value is None else self.expand(value, tuple(seen) + (word,), constants)
        return re.sub(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|[A-Za-z_]\w*', replace, text)

    def macro_lines(self, text):
        """The C files' function-like macros that text uses."""
        out, pending = OrderedDict(), re.findall(r"[A-Za-z_]\w*", text)
        while pending:
            name = pending.pop()
            if name in self.function_macros and name not in out:
                head, body = self.function_macros[name].split(")", 1)
                out[name] = head + ")" + self.expand(body)
                pending += re.findall(r"[A-Za-z_]\w*", out[name])
        return list(out.values()), ["#undef %s" % name for name in out]

    def type_lines(self, text):
        """Definitions of the C files' own types and constants that text uses."""
        found, pending, done = {}, re.findall(r"[A-Za-z_]\w*", text), set()
        constants = OrderedDict()
        while pending:
            name = pending.pop()
            if name in done:
                continue
            done.add(name)
            if name in self.type_texts:
                found[self.type_texts[name][:2]] = self.expand(
                    self.type_texts[name][2], constants=False)
                pending += re.findall(r"[A-Za-z_]\w*", self.type_texts[name][2])
            elif name in self.const_variables:
                constants[name] = "static %s %s = %s;" % (
                    self.variables[name], name, self.expand(self.constants[name]))
        return list(constants.values()) + [found[key] for key in sorted(found)]


class Index:
    """The C++ declarations the C sources might be referring to."""

    def __init__(self, tu, wanted):
        self.wanted = wanted
        self.variables, self.types, self.constants = {}, {}, {}
        self.functions = OrderedDict()  # C name -> {signature: cursor}
        self.templates = {}             # C name -> (cursor, qualified name)
        self.class_templates = {}       # C name -> qualified name
        self.macros = {}                # name -> cursor
        self.setup = None
        self.probe = {}                 # cbridge_probe_* declarations
        self._visit(tu.cursor, "", "")

    def _put(self, table, names, value):
        for name in names:
            if name in self.wanted:
                table.setdefault(name, value)

    def _visit(self, node, c_prefix, cpp_prefix):
        for c in node.get_children():
            kind, name = c.kind, c.spelling
            if kind == CK.MACRO_DEFINITION:
                if c.location.file is not None:
                    self.macros[name] = c
                continue
            if kind in (CK.LINKAGE_SPEC, CK.UNEXPOSED_DECL):
                self._visit(c, c_prefix, cpp_prefix)
                continue
            if kind == CK.NAMESPACE:
                if name != "std" and not name.startswith("__"):
                    c_ns = c_prefix if name == "arduino" else c_prefix + name + "_"
                    self._visit(c, c_ns, cpp_prefix + name + "::")
                continue
            if name.startswith("cbridge_probe_"):
                self.probe[name] = c
                continue
            names = (c_prefix + name, name)
            qualified = cpp_prefix + name
            if kind == CK.VAR_DECL:
                if c.semantic_parent.kind in RECORDS:
                    continue  # int Class::member = 1;
                self._put(self.variables, names, (c, qualified))
            elif kind == CK.FUNCTION_TEMPLATE:
                self._put(self.templates, names, (c, qualified))
            elif kind == CK.CLASS_TEMPLATE:
                self._put(self.class_templates, names, qualified)
            elif kind == CK.FUNCTION_DECL:
                if name == "setup" and not cpp_prefix:
                    self.setup = c
                for n in names:
                    if n in self.wanted:
                        self._add_function(n, c, qualified)
                        break
            elif kind in RECORDS or kind in (CK.TYPEDEF_DECL, CK.TYPE_ALIAS_DECL):
                if kind not in RECORDS or c.is_definition():
                    self._put(self.types, names, c.type)
                if kind in RECORDS and any(n in self.wanted for n in names):
                    self._members(c, names, qualified)
            elif kind == CK.ENUM_DECL:
                self._enum(c, names, c_prefix, cpp_prefix, qualified)

    def _enum(self, c, names, c_prefix, cpp_prefix, qualified):
        named = c.spelling and not is_anonymous(c.spelling)
        if named:
            self._put(self.types, names, c.type)
        for e in c.get_children():
            if e.kind != CK.ENUM_CONSTANT_DECL:
                continue
            found = [c_prefix + e.spelling]
            if not c.is_scoped_enum():
                found.append(e.spelling)
            if named:
                found += [n + "_" + e.spelling for n in names]
            self._put(self.constants, found, e.enum_value)

    def _members(self, record, names, qualified):
        for c in record.get_children():
            if c.access_specifier != AccessSpecifier.PUBLIC:
                continue
            if c.kind == CK.ENUM_DECL:
                for n in names:
                    self._enum(c, (n + "_" + c.spelling,), n + "_", "", "")
            elif c.kind == CK.VAR_DECL:
                self._put(self.variables, [n + "_" + c.spelling for n in names],
                          (c, qualified + "::" + c.spelling))
            elif c.kind in RECORDS or c.kind in (CK.TYPEDEF_DECL, CK.TYPE_ALIAS_DECL):
                if c.spelling and not is_anonymous(c.spelling):
                    self._put(self.types, [n + "_" + c.spelling for n in names], c.type)

    def _add_function(self, name, c, qualified):
        signature = tuple(a.type.get_canonical().spelling for a in c.get_arguments())
        overloads = self.functions.setdefault(name, OrderedDict())
        # a later redeclaration may be the one that adds the default arguments
        if signature not in overloads or \
                default_arg_count(c) > default_arg_count(overloads[signature][0]):
            overloads[signature] = (c, qualified)

    def macro(self, name):
        """(parameters or None, body tokens) of a macro, or None."""
        cursor = self.macros.get(name)
        if cursor is None:
            return None
        tokens = list(cursor.get_tokens())
        words = [t.spelling for t in tokens]
        if len(words) > 2 and words[1] == "(" and \
                tokens[1].extent.start.offset == tokens[0].extent.end.offset:
            close = words.index(")")
            return "".join(words[2:close]).split(","), words[close + 1:]
        return None, words[1:]


def join_tokens(words):
    text = " ".join(words)
    text = text.replace("( ", "(").replace(" )", ")").replace(" ,", ",")
    return re.sub(r"(\w) \(", r"\1(", text)


def to_c_casts(text):
    return re.sub(r"\b(?:reinterpret|static|const)_cast\s*<\s*([^<>]+?)\s*>", r"(\1)", text)


class Bridge:
    """Generates the wrapper for one project.

    clang_args: compiler flags; sources: the project's C files (cbridge_scan.Sources);
    strict: fail on any parse error in the C++ headers (for tests).
    """

    def __init__(self, clang_args, sources, strict=False):
        self.args = expand_response_files(clang_args)
        active = active_code(sources, c_args(self.args)).texts
        # the project's own C++ headers are part of the C++ API, not of the C code
        self.cpp_headers = [path for path, text in active.items() if is_cpp_header(path, text)]
        self.originals = {path: text for path, text in sources.texts.items()
                          if path not in self.cpp_headers}
        self.lowered = {path: Lowered(text) for path, text in active.items()
                        if path not in self.cpp_headers}
        self.sources = self.written = Sources(
            {path: lowered.text for path, lowered in self.lowered.items()})
        self.mentioned = set()   # classes needed although the C code never names them
        self.sized = set()       # classes whose objects exist in C code
        self.native = set()      # objects declared with C++ syntax
        self.calls = OrderedDict()  # expressions that run in C++: key -> Call
        self.own = {}            # path -> [Function], the functions of the C files
        self.exports = {}        # path -> static variables and functions C++ uses
        self.template_aliases = OrderedDict()  # C name -> 'Ring<int, 4>'
        self.strict = strict
        self.diagnostics, self.skipped, self.warnings = [], [], []
        self.shims = []          # headers C cannot include directly
        self.requests = OrderedDict()  # key -> (index, probe lines)
        self.opaque = set()
        self._find_headers()
        self.project = ProjectC(self.sources, c_args(self.args), self.shims, self.cpp_headers)
        # classes written in the C files: [(path, line, C++ code)]
        self.own_classes = [(path, line, self.project.expand(strip_comments(code), (), False))
                            for path, lowered in self.lowered.items()
                            for line, code in lowered.cpp]
        # name -> (type, constructor arguments, array dimensions, arguments are elements)
        self.declared = OrderedDict()
        for name, typ, ctor, _ in self.sources.objects:
            self.declared[name] = (self.project.expand(typ), self.project.expand(ctor), "", False)

    # -- headers ----------------------------------------------------------
    def _find_headers(self):
        """Sort headers into C++ ones (need a shim in C) and plain C ones."""
        local = {os.path.basename(p) for p in self.sources.texts}
        wanted = [h for h in self.sources.includes
                  if os.path.basename(h) not in local and h != "cbridge.h"]
        self.includes, self.c_includes = [], []
        own = {os.path.basename(h): h for h in self.cpp_headers}
        wanted = [h for h in wanted if os.path.basename(h) not in own]
        self.own_includes = [own[name] for name in OrderedDict.fromkeys(
            os.path.basename(h) for h in self.sources.includes) if name in own]
        for header in OrderedDict.fromkeys(wanted):
            if header == "Arduino.h":
                continue
            self.includes.append(header)
            tu = parse_text("cbridge_check.c", "#include <Arduino.h>\n#include <%s>\n" % header,
                            c_args(self.args))
            problems = [d for d in errors(tu)]
            missing = [d for d in problems if "'%s' file not found" % header in d.spelling]
            if missing:  # <vector> is only there for C++
                tu = parse_text(PROBE_FILE, "#include <Arduino.h>\n#include <%s>\n" % header,
                                ["-x", "c++"] + self.args)
                missing = [d for d in errors(tu) if "'%s' file not found" % header in d.spelling]
            if missing:
                raise RuntimeError(
                    "cbridge: header <%s> not found. Is its library installed in this project?"
                    % header)
            (self.shims if problems else self.c_includes).append(header)
        self.includes += self.own_includes
        tu = parse_text("cbridge_check.c", "#include <Arduino.h>\n" + "".join(
            "#include <%s>\n" % h for h in self.c_includes), c_args(self.args), macros=True)
        self.scope = Scope(tu)

    # -- parsing ----------------------------------------------------------
    def request(self, key, make_lines):
        """Ask for extra probe lines; True once they are part of the parsed source."""
        if key not in self.requests:
            self.requests[key] = (len(self.requests), make_lines(len(self.requests)))
            self.incomplete = True
        return self.requests[key][0] if self.requests[key][0] < self.parsed_requests else None

    def _own_code(self):
        """Type definitions of the C files that C++ code needs."""
        text = [code for _, _, code in self.own_classes] + list(self.template_aliases.values())
        for call in self.calls.values():
            text += [call.code] + [type_ for _, type_ in call.variables]
        text += [lines for key, (_, lines) in self.requests.items() if key[0] == "call"
                 for lines in lines]
        return self.project.type_lines("\n".join(text))

    def _probe_source(self):
        lines = ["#include <Arduino.h>"] + ["#include <%s>" % h for h in self.includes]
        lines += ["template <class T> using cbridge_type = T;"] + self._own_code()
        lines += [code for _, _, code in self.own_classes]
        lines += ["typedef %s %s;" % (cpp, name) for name, cpp in self.template_aliases.items()]
        for name, spec in self.declared.items():
            if spec:
                lines.append("extern %s *cbridge_probe_obj_%s;" % (spec[0], name))
                lines.append("extern %s %s%s;" % (spec[0], name, spec[2]))
        self.request_lines = {}  # key -> (first line, last line)
        for key, (_, extra) in self.requests.items():
            first = "\n".join(lines).count("\n") + 2
            lines += extra
            self.request_lines[key] = first, first + len(extra) - 1
        return "\n".join(lines) + "\n"

    def _parse(self):
        self.parsed_requests = len(self.requests)
        tu = parse_text(PROBE_FILE, self._probe_source(), ["-x", "c++"] + self.args, macros=True)
        if self.parsed_requests == 0:
            # as text: diagnostic objects must not outlive their translation unit
            self.diagnostics = ["%s:%d: %s" % (d.location.file, d.location.line, d.spelling)
                                for d in errors(tu)]
            if self.strict and self.diagnostics:
                raise RuntimeError("cbridge: clang reported errors:\n%s" % self._diag_text())
        self.tu = tu
        self.index = Index(tu, self.wanted)

    def _diag_text(self):
        return "\n".join("  %s" % d for d in self.diagnostics[:10])

    # -- classes ----------------------------------------------------------
    def _template_members(self, decl, spelling):
        """Methods and bases of a class template instance.

        libclang does not list the members of implicit instantiations, so the
        template's own members are re-declared with the arguments filled in.
        """
        template = ci.conf.lib.clang_getSpecializedCursorTemplate(decl)
        if template is None or template.kind not in (CK.CLASS_TEMPLATE,):
            return [], []
        names, members, bases = [], [], []
        for c in template.get_children():
            if c.kind in (CK.TEMPLATE_TYPE_PARAMETER, CK.TEMPLATE_NON_TYPE_PARAMETER):
                names.append(c.spelling)
            elif c.kind in (CK.CXX_METHOD, CK.CONSTRUCTOR) and \
                    c.access_specifier == AccessSpecifier.PUBLIC and \
                    not c.spelling.startswith("operator"):
                members.append(c)
            elif c.kind == CK.CXX_BASE_SPECIFIER and c.access_specifier == AccessSpecifier.PUBLIC:
                bases.append(c)
        inner = spelling[spelling.index("<") + 1:spelling.rindex(">")]
        values = dict(zip(names, split_args(inner, angles=True)))

        def fill(t):
            return re.sub(r"[A-Za-z_]\w*", lambda m: values.get(m.group(0), m.group(0)), t)

        def lines(n):
            out = ["struct cbridge_probe_t%d : %s {" % (n, spelling)]
            for i, m in enumerate(members):
                if m.kind == CK.CXX_METHOD:
                    out.append("using r%d = %s;" % (i, fill(m.result_type.spelling)))
                for j, a in enumerate(m.get_arguments()):
                    out.append("using a%d_%d = %s;" % (i, j, fill(a.type.spelling)))
            for i, b in enumerate(bases):
                out.append("using b%d = %s;" % (i, fill(b.type.spelling)))
            return out + ["};"]

        n = self.request(("template", spelling), lines)
        if n is None:
            return [], []
        types = {c.spelling: c.type for c in self.index.probe["cbridge_probe_t%d" % n].get_children()
                 if c.kind == CK.TYPE_ALIAS_DECL}
        methods = []
        for i, m in enumerate(members):
            count = len(list(m.get_arguments()))
            params = [types.get("a%d_%d" % (i, j)) for j in range(count)]
            result = types.get("r%d" % i)
            if None in params or (m.kind == CK.CXX_METHOD and result is None):
                continue
            method = Method(m.spelling, params, default_arg_count(m), result, spelling,
                            m.is_static_method(), m.type.kind == TK.FUNCTIONPROTO and
                            m.type.is_function_variadic(), m)
            methods.append(method)
        return methods, [types[k] for k in sorted(types) if k.startswith("b")]

    def _members(self, t):
        """(methods and constructors, base types, public fields) declared in class t."""
        decl = canonical_record(t)
        spelling = re.sub(r"\b(?:const|volatile) ", "", t.get_canonical().spelling)
        methods, bases, fields = [], [], []
        for c in decl.get_children():
            if c.access_specifier != AccessSpecifier.PUBLIC:
                continue
            if c.kind == CK.CONVERSION_FUNCTION and c.result_type.get_canonical().kind == TK.BOOL:
                methods.append(Method("cbridge_bool", [], 0, c.result_type, spelling, cursor=c))
            elif c.kind in (CK.CXX_METHOD, CK.CONSTRUCTOR):
                if not c.spelling.startswith("operator") and not c.is_deleted_method():
                    methods.append(Method.from_cursor(c, spelling))
            elif c.kind == CK.CXX_BASE_SPECIFIER:
                bases.append(c.type)
            elif c.kind == CK.FIELD_DECL and c.spelling:
                fields.append(c)
        if t.get_canonical().get_num_template_arguments() > 0 and not methods:
            methods, bases = self._template_members(decl, spelling)
        return methods, bases, fields

    def _hierarchy(self, t):
        """t and its public bases, most derived first."""
        out, queue, seen = [], [t], set()
        while queue:
            cls = queue.pop(0)
            key = cls.get_canonical().spelling
            if key in seen or canonical_record(cls) is None:
                continue
            seen.add(key)
            members = self._members(cls)
            out.append((cls, members))
            queue += members[1]
        return out

    def _variants(self, method, make_call, self_param=None, result=None):
        """One Variant per accepted argument count."""
        out = []
        total = len(method.params)
        for n in range(total - method.defaults, total + 1):
            try:
                mapped_result = result or self.mapper.result(method.result)
                params = [self.mapper.value(t) for t in method.params[:n]]
            except Unsupported as exc:
                self.skips.append((method.name, n, str(exc)))
                continue
            out.append(Variant(method.name, params, mapped_result, make_call, self_param))
            texts = [self.mapper.from_text(t) for t in method.params[:n]]
            if any(texts):
                out.append(Variant(method.name, [t or p for t, p in zip(texts, params)],
                                   mapped_result, make_call, self_param))
        return out

    @staticmethod
    def _ambiguous(methods):
        """(name, argument types) that several overloads accept equally well through their
        default arguments. Such calls do not compile in C++ either."""
        counts = {}
        for m in methods:
            types = [re.sub(r"^const |[ &]+$", "", t.get_canonical().spelling) for t in m.params]
            for n in range(len(types) - m.defaults, len(types) + 1):
                key = (m.name, tuple(types[:n]))
                counts[key] = counts.get(key, 0) + 1
        return {key for key, count in counts.items() if count > 1}

    def _drop_ambiguous(self, method, variants, ambiguous):
        types = [re.sub(r"^const |[ &]+$", "", t.get_canonical().spelling) for t in method.params]
        return [v for v in variants
                if (method.name, tuple(types[:len(v.params)])) not in ambiguous]

    def _class_api(self, prefix, t, target, as_class):
        """target: C++ expression of the object. as_class: functions take 'self'."""
        self.skips = []
        spelling = re.sub(r"\b(?:const|volatile) ", "", t.get_canonical().spelling)
        self_param = None
        if as_class:
            self_param = Mapped("%s *" % self.mapper.record(t), "%s *" % spelling)
            const_self = Mapped("const " + self_param.c, "const " + self_param.cpp)
        variants, seen, field_list, has_print = [], set(), [], False
        hierarchy = self._hierarchy(t)
        # overloads share the type of 'self', so it is const only if all of them are const
        mutating = {m.name for _, (methods, _, _) in hierarchy for m in methods
                    if not m.cursor.is_const_method()}
        for i, (cls, (methods, _, fields)) in enumerate(hierarchy):
            owner = re.sub(r"\b(?:const|volatile) ", "", cls.get_canonical().spelling)
            base = target if i == 0 else "static_cast<%s &>(%s)" % (owner, target)
            has_print |= record_name(owner) == "Print"
            ambiguous = self._ambiguous([m for m in methods if not m.cursor.is_const_method()])
            for m in methods:
                if m.cursor.kind == CK.CONSTRUCTOR:
                    continue
                key = (m.name, tuple(p.get_canonical().spelling for p in m.params))
                if key in seen:
                    continue
                seen.add(key)
                if m.variadic:
                    if m.name != "printf":
                        self.skips.append((m.name, len(m.params), "takes '...' arguments"))
                    continue
                this = const_self if as_class and m.name not in mutating else self_param
                if this is not self_param and i:
                    base = "static_cast<const %s &>(%s)" % (owner, target)
                elif i:
                    base = "static_cast<%s &>(%s)" % (owner, target)
                if m.cursor.kind == CK.CONVERSION_FUNCTION:
                    found = self._variants(m, "static_cast<bool>(%s){}" % base, this)
                elif m.static:
                    found = self._variants(m, "%s::%s({})" % (owner, m.name))
                else:
                    found = self._variants(m, "%s.%s({})" % (base, m.name), this)
                variants += self._drop_ambiguous(m, found, ambiguous)
            base = target if i == 0 else "static_cast<%s &>(%s)" % (owner, target)
            field_list += [(f, "%s.%s" % (base, f.spelling)) for f in fields]
            if i:
                try:
                    up = Mapped("%s *" % self.mapper.record(cls), "%s *" % owner)
                    variants.append(Variant("as_" + record_name(owner), [], up,
                                            "&static_cast<%s &>(%s)" % (owner, target), self_param))
                except Unsupported:
                    pass
        if has_print:
            variants = [v for v in variants if v.name != "printf"]
            variants.append(PrintfVariant(target, self_param))
        taken = {v.name for v in variants}
        for f, expr in field_list:
            if f.spelling not in taken:
                found = self._field_access(f, expr, self_param)
                for v in found:
                    v.field = True
                variants += found
        if as_class:
            variants += self._lifetime(t, spelling, hierarchy[0][1][0], self_param)
        return Api(prefix, self._name(prefix, variants))

    def _field_access(self, field, expr, self_param):
        """field(): its value, or a pointer for structs and arrays; set_field(value)."""
        ct = field.type.get_canonical()
        expr = expr.replace("{", "{{").replace("}", "}}")
        try:
            if field.is_bitfield() or ct.kind in ARITHMETIC or ct.kind in (TK.ENUM, TK.POINTER):
                value = self.mapper.value(ct)
                out = [Variant(field.spelling, [], value, expr, self_param)]
                if not ct.is_const_qualified():
                    out.append(Variant("set_" + field.spelling, [value], Mapped("void"),
                                       expr + " = {}", self_param))
                return out
            if ct.kind == TK.RECORD and self.mapper.is_string(ct):
                return [Variant(field.spelling, [], Mapped(
                            "const char *", ret="({}).c_str()").marked(text=True), expr, self_param),
                        Variant("set_" + field.spelling, [Mapped("const char *")], Mapped("void"),
                                expr + " = {}", self_param)]
            if ct.kind == TK.RECORD:
                return [Variant(field.spelling, [], Mapped(
                    self.mapper.pointer(ct), "%s *" % ct.spelling,
                    ret="&({})").marked(reference=True), expr, self_param)]
            if ct.kind == TK.CONSTANTARRAY:
                element = ct.element_type.get_canonical()
                return [Variant(field.spelling, [], Mapped(
                    self.mapper.pointer(element), "%s *" % element.spelling), expr, self_param)]
            raise Unsupported("unsupported field type '%s'" % field.type.spelling)
        except Unsupported as exc:
            self.skips.append((field.spelling, 0, str(exc)))
            return []

    def _lifetime(self, t, spelling, methods, self_param):
        """Class_new(...) and Class_delete(self)."""
        decl = canonical_record(t)
        out = []
        prefix = record_name(spelling) + "_cbridge_"
        helpers = [name for name in ("init", "temp") if prefix + name in self.sources.words]
        if prefix + "init_all" in self.sources.words:
            out.append(Variant("cbridge_init_all", [Mapped("size_t"), Mapped("size_t")],
                               Mapped("cbridge_array"), "cbridge_make_all<%s>(self, {})" % spelling,
                               self_param))
        if prefix + "end_all" in self.sources.words:
            out.append(Variant("cbridge_end_all", [], Mapped("void"),
                               "cbridge_end_all<%s>(self{})" % spelling, Mapped("cbridge_array *")))
        slot = Mapped(prefix + "slot *", "cbridge_slot<%s> *" % spelling)
        for name, live, made in (("slot_use", "true", Mapped(self_param.c, self_param.cpp)),
                                 ("slot_end", "false", Mapped("void"))):
            if prefix + name in self.sources.words:
                code = "cbridge_use<%s>(self{}, %s)" % (spelling, live)
                out.append(Variant("cbridge_" + name, [], made, code, slot))
        calls = {"new": "new %s({})", "init": "new ((void *)self, cbridge_place()) %s({})",
                 "temp": "%s({})"}

        def constructor(m, name):
            m.name = name if name == "new" else "cbridge_" + name
            made = result
            if name == "temp":
                self.mapper.keep_ids += 1
                made = Mapped(result.c, result.cpp, ret="cbridge_keep<%d>({})" %
                              self.mapper.keep_ids)
            return self._variants(m, calls[name] % spelling,
                                  self_param if name == "init" else None, made)

        if not decl.is_abstract_record():
            declared = [c for c in decl.get_children() if c.kind == CK.CONSTRUCTOR]
            result = Mapped("%s *" % self_param.c[:-2], "%s *" % spelling)
            for m in methods:
                if m.cursor.kind == CK.CONSTRUCTOR and not m.cursor.is_move_constructor():
                    for name in ["new"] + helpers:
                        out += constructor(m, name)
            if not declared and not out:
                for name in ["new"] + helpers:
                    out += constructor(Method("new", [], 0, t, spelling), name)
            const = Mapped("const %s *" % self_param.c[:-2], "const %s *" % spelling)
            for name, code in (("copy", "new ((void *)self, cbridge_place()) %s(*{})" % spelling),
                               ("assign", "(void)(*self = *{})"), ("end", "cbridge_destroy(self{})")):
                if prefix + name in self.sources.words:
                    out.append(Variant("cbridge_" + name, [const] if name != "end" else [],
                                       result if name == "copy" else Mapped("void"), code, self_param))
        out.append(Variant("delete", [], Mapped("void"), "delete self", self_param))
        return out

    # -- naming -----------------------------------------------------------
    def _name(self, prefix, variants):
        """Group overloads by name and give every variant a unique C name."""
        groups = OrderedDict()
        # exact C types win over converted ones (const char * over String)
        for v in sorted(variants, key=lambda v: any(p.converted for p in v.params)):
            group = groups.setdefault(v.name, [])
            key = [p.c for p in v.all_params()]
            if key not in [[p.c for p in o.all_params()] for o in group]:
                group.append(v)
        for name in list(groups):
            base = "%s_%s" % (prefix, name) if prefix else name
            if prefix and base in self.reserved:
                del groups[name]  # the project or a C header defines this name itself
                continue
            for v in groups[name]:
                candidate = base if prefix else "cbridge_" + base
                if len(groups[name]) > 1:
                    candidate += "_" + ("_".join(sanitize(p.c) for p in v.params) or "void")
                unique, i = candidate, 2
                while unique in self.used_names:
                    unique, i = "%s_%d" % (candidate, i), i + 1
                self.used_names.add(unique)
                v.c_name = unique
        for name, n, reason in self.skips:
            self.skipped.append("%s.%s(%d args): %s" % (prefix, name, n, reason))
        return groups

    def _used(self, base, v):
        return base in self.sources.words or v.c_name in self.sources.words

    # -- overload dispatch --------------------------------------------------
    @staticmethod
    def _select(variants, index, count):
        """Expression choosing the overload from the types of the arguments."""
        if len(variants) == 1 or index == count:
            return variants[0].c_name
        by_type = OrderedDict()
        for v in variants:
            by_type.setdefault(v.all_params()[index].c, []).append(v)
        if len(by_type) == 1:
            return Bridge._select(variants, index + 1, count)
        chosen = {t: Bridge._select(vs, index + 1, count) for t, vs in by_type.items()}
        numeric = [t for t in by_type if t in C_ARITHMETIC]
        others = [t for t in by_type if t not in C_ARITHMETIC]
        cases = OrderedDict()
        if numeric:
            for t, preferred in C_ARITHMETIC.items():
                best = t if t in chosen else next((p for p in preferred if p in chosen), numeric[0])
                cases[t] = chosen[best]
        for t in others:
            cases[t] = chosen[t]
        for t in others:
            if t.startswith("const ") and t.endswith("*"):
                cases.setdefault(t[len("const "):], chosen[t])
        cases["default"] = chosen[(others or numeric)[0]]
        return "_Generic((a%d), %s)" % (
            index, ", ".join("\\\n    %s: %s" % item for item in cases.items()))

    @staticmethod
    def _dispatch(base, group):
        """Macros letting C call base(args) like the overloaded C++ function."""
        by_count = OrderedDict()
        for v in group:
            by_count.setdefault(len(v.all_params()), []).append(v)
        lines = ["#define %s(...) CBRIDGE_CAT(%s_N, CBRIDGE_NARGS(__VA_ARGS__))(__VA_ARGS__)"
                 % (base, base)]
        for n, variants in by_count.items():
            if n > MAX_DISPATCH_ARGS:
                continue
            params = ", ".join("a%d" % i for i in range(n))
            lines.append("#define %s_N%d(%s) %s(%s)" % (
                base, n, params, Bridge._select(variants, 0, n), params))
        return "\n".join(lines)

    # -- things the C code mentions -----------------------------------------
    def _objects(self):
        """(name, type, header lines, C++ lines) for every object to expose."""
        out = OrderedDict()
        for name, spec in self.declared.items():
            probe = self.index.probe.get("cbridge_probe_obj_%s" % name)
            t = probe.type.get_pointee() if probe is not None else None
            if t is None or canonical_record(t) is None:
                raise RuntimeError("cbridge: unknown C++ class '%s' for object '%s'. Include the "
                                   "header that declares it.\n%s" % (spec[0], name, self._diag_text()))
            args = (" = {%s}" if spec[3] else "(%s)") % spec[1] if spec[1] else ""
            out[name] = (t, name, None, ["%s %s%s%s;" % (spec[0], name, spec[2], args)])
        wanted = list(self.index.variables) + [m for m in self.index.macros if m in self.wanted]
        for name in sorted(set(wanted)):
            if name in out or name in self.project.names:
                continue
            found = self._existing_object(name)
            if found:
                out[name] = found
        return out

    def _existing_object(self, name):
        actual, macro = name, self.index.macro(name)
        while macro and macro[0] is None and len(macro[1]) == 1 and macro[1][0] != actual:
            actual, macro = macro[1][0], self.index.macro(macro[1][0])
        if actual not in self.wanted and actual != name:
            self.wanted.add(actual)
            self.incomplete = True
            return None
        variable = self.index.variables.get(actual)
        if variable:
            cursor, qualified = variable
            if canonical_record(cursor.type) and cursor.type.get_canonical().kind == TK.RECORD:
                if re.match(r"(const )?std::", cursor.type.get_canonical().spelling):
                    return None
                if cursor.linkage != ci.LinkageKind.EXTERNAL:
                    return cursor.type, qualified, (None, None), []  # no symbol to share
                return cursor.type, qualified, (actual, cursor.mangled_name), []
            if cursor.type.get_canonical().kind not in REFERENCES:
                return None
        elif not macro or macro[0] is not None or not macro[1] or \
                not re.match(r"[(*A-Za-z_]", macro[1][0]) or \
                not any(w in self.index.variables or "::" in macro[1] for w in macro[1]):
            return None
        n = self.request(("expr", name), lambda n: [
            "template <class T> T *cbridge_probe_f%d(T &);" % n,
            "extern decltype(cbridge_probe_f%d(%s)) cbridge_probe_e%d;" % (n, name, n)])
        probe = self.index.probe.get("cbridge_probe_e%s" % n)
        if probe is None or probe.type.get_canonical().kind != TK.POINTER:
            return None
        t = probe.type.get_canonical().get_pointee()
        if t.get_canonical().kind != TK.RECORD:
            return None
        return t, name, (None, None), []

    def _emit_object(self, name, found, header, cpp):
        t, expr, external, definition = found
        cpp += definition
        if name not in self.sources.words | self.written.words:
            return
        try:
            c_type = self.mapper.record(t)
        except Unsupported:
            return
        if external is None:
            header.append("extern %s %s%s;" % (c_type, name, self.declared[name][2]))
        elif external[0]:
            symbol = ""
            if external[1].lstrip("_") != external[0].lstrip("_"):
                symbol = ' __asm__("%s")' % external[1]
            if external[0] not in self.scope.names:
                header.append("extern %s %s%s;" % (c_type, external[0], symbol))
            if external[0] != name:
                header += ["#undef %s" % name, "#define %s %s" % (name, external[0])]
        else:
            spelling = t.get_canonical().spelling
            if t.get_canonical().is_const_qualified():
                c_type = "const " + c_type
            header += ["extern %s *const cbridge_p_%s;" % (c_type, name), "#undef %s" % name,
                       "#define %s (*cbridge_p_%s)" % (name, name)]
            cpp += ['extern "C" { extern %s *const cbridge_p_%s; }' % (spelling, name),
                    "%s *const cbridge_p_%s = &(%s);" % (spelling, name, expr)]

    def _functions(self):
        variants = OrderedDict()
        for name, overloads in self.index.functions.items():
            if name in self.project.names or name in self.objects or \
                    name in ("setup", "loop", "main"):
                continue
            cursors = [c for c, _ in overloads.values()]
            visible = name in self.scope.functions
            extra = [c for c in cursors if c.mangled_name.lstrip("_") != name or
                     default_arg_count(c)]
            if visible and not extra:
                continue
            if all(c.location.is_in_system_header for c in extra or cursors) and visible:
                continue
            self.skips = []
            group = []
            for c, qualified in overloads.values():
                m = Method.from_cursor(c)
                if m.variadic:
                    self.skips.append((name, len(m.params), "takes '...' arguments"))
                    continue
                m.name = name
                group += self._variants(m, "::%s({})" % qualified)
            variants.update(self._name("", group))
        for name, (cursor, qualified) in self.index.templates.items():
            if name in self.index.functions or name in self.project.names or \
                    name in self.scope.functions or name in self.scope.macros or \
                    name in self.index.macros or cursor.location.is_in_system_header:
                continue
            self.skips = []
            variants.update(self._name("", self._template_function(name, cursor, qualified)))
        return Api("", variants)

    @staticmethod
    def _template_function(name, cursor, qualified):
        """Numeric templates such as Teensy's map(): one version for long, one for double."""
        generic = {c.spelling for c in cursor.get_children() if c.kind == CK.TEMPLATE_TYPE_PARAMETER}
        params = [c for c in cursor.get_children() if c.kind == CK.PARM_DECL]
        params = params[:len(params) - sum(
            any(t.spelling == "=" for t in p.get_tokens()) for p in params)]
        if not params or any(re.sub(r"\bconst |[ &]", "", p.type.spelling) not in generic
                             for p in params):
            return []
        return [Variant(name, [Mapped(t) for _ in params], Mapped(t), "::%s({})" % qualified)
                for t in ("long", "double")]

    def _constants(self, header, cpp):
        """Enum constants, const variables, macros and type names used by the C code."""
        done, pending = set(), [w for w in sorted(self.sources.words)]
        macro_lines = []
        while pending:
            name = pending.pop(0)
            if name in done or name in self.project.names or name in self.objects:
                continue
            done.add(name)
            if name in self.scope.macros or name in self.scope.names or name in self.scope.types:
                if name not in self.index.functions or name in self.scope.macros:
                    continue
            if name in self.index.macros:
                macro = self.index.macro(name)
                if name in self.index.functions or not macro[1]:
                    continue
                text = to_c_casts(join_tokens(macro[1]))
                params = "" if macro[0] is None else "(%s)" % ", ".join(macro[0])
                macro_lines.append("#define %s%s %s" % (name, params, text))
                used = [w for w in re.findall(r"[A-Za-z_]\w*", text) if w not in (macro[0] or [])]
                missing = [w for w in used if w not in self.wanted]
                if missing:
                    self.wanted.update(missing)
                    self.incomplete = True
                pending += used
            elif name in self.index.constants:
                header.append("enum { %s = %d };" % (name, self.index.constants[name]))
            elif name in self.index.variables:
                self._variable(name, header, cpp)
            elif name in self.index.types and name not in self.apis_by_name:
                self._type_name(name, header)
        return macro_lines

    def _variable(self, name, header, cpp):
        cursor, qualified = self.index.variables[name]
        ct = cursor.type.get_canonical()
        if ct.is_const_qualified() and (ct.kind in INTEGERS or ct.kind == TK.ENUM):
            n = self.request(("const", name), lambda n: [
                "enum cbridge_probe_c%d : long long { cbridge_v%d = (long long)(%s) };"
                % (n, n, qualified)])
            probe = self.index.probe.get("cbridge_probe_c%s" % n)
            if n is None:
                return
            if not any("cbridge_v%d" % n in d.spelling or
                       (d.location.file and d.location.file.name == PROBE_FILE and
                        d.location.line == probe.location.line) for d in errors(self.tu)):
                value = next(iter(probe.get_children())).enum_value
                header.append("enum { %s = %d };" % (name, value))
                return
        try:
            if ct.kind in (TK.CONSTANTARRAY, TK.INCOMPLETEARRAY):
                element = ct.element_type
                c, expr, value = self.mapper.pointer(element), qualified, "cbridge_p_%s"
                spelling = "%s *" % element.get_canonical().spelling
                # canonical array types can lose the const of their elements
                if "const " not in c and re.search(r"\bconst\b", cursor.type.spelling):
                    c, spelling = "const " + c, "const " + spelling
            else:
                c, expr, value = self.mapper.pointer(ct), "&" + qualified, "(*cbridge_p_%s)"
                spelling = "%s *" % ct.spelling
        except Unsupported as exc:
            self.skipped.append("%s: %s" % (name, exc))
            return
        header += ["extern %sconst cbridge_p_%s;" % (c, name),
                   "#define %s %s" % (name, value % name)]
        cpp += ['extern "C" { extern %sconst cbridge_p_%s; }' % (spelling, name),
                "%sconst cbridge_p_%s = %s;" % (spelling, name, expr)]

    def _type_name(self, name, header):
        t = self.index.types[name]
        ct = t.get_canonical()
        try:
            if ct.kind == TK.ENUM:
                c = self.mapper._enum_base(ct)
            elif ct.kind == TK.RECORD:
                c = self.mapper.record(ct)
            else:
                c = self.mapper.value(ct).c
        except Unsupported as exc:
            self.skipped.append("%s: %s" % (name, exc))
            return
        if c != name:
            header.append("typedef %s %s;" % (c, name))

    def _method_macros(self, api):
        """Library macros wrapping a method call, such as
        '#define loadSequence(f) loadWrapper(f, sizeof(f))', used as obj_loadSequence(f)."""
        out = []
        for word in sorted(self.sources.words):
            if not word.startswith(api.prefix + "_"):
                continue
            name = word[len(api.prefix) + 1:]
            if self._wraps_method(api, name):
                params, body = self.index.macro(name)
                out.append("#define %s(%s) %s_%s" % (word, ", ".join(params), api.prefix,
                                                     join_tokens(body)))
                self.sources.words.add("%s_%s" % (api.prefix, body[0]))
        return out

    def _wraps_method(self, api, name):
        macro = self.index.macro(name)
        if name in api.groups or not macro or macro[0] is None:
            return False
        body = macro[1]
        return len(body) > 2 and body[0] in api.groups and body[1] == "(" and body[-1] == ")"

    def _entry_needed(self):
        """True if the core calls a C++-mangled setup(), which C cannot define.

        Cores that declare setup()/loop() as extern "C" let C define them directly.
        """
        if not self.project.defines_setup:
            return False
        return self.index.setup is not None and \
            self.index.setup.mangled_name not in ("setup", "_setup")

    def _warn_unknown(self, apis):
        for api in apis:
            known = set()
            for name, group in api.groups.items():
                known.add("%s_%s" % (api.prefix, name))
                known.update(v.c_name for v in group)
            for word in sorted(self.sources.words):
                if not word.startswith(api.prefix + "_") or word in known or \
                        word in self.project.names or word in self.scope.names or \
                        word in self.scope.macros or word in self.scope.types or \
                        word in self.index.constants or word in self.index.variables or \
                        word in self.index.functions or word in self.index.macros or \
                        word in self.index.types or word in self.forwarded or \
                        word.endswith("_cbridge_slot") or \
                        any(a is not api and word.startswith(a.prefix + "_") and
                            len(a.prefix) > len(api.prefix) for a in apis):
                    continue
                name = word[len(api.prefix) + 1:]
                reasons = [s.split(": ", 1)[1] for s in self.skipped
                           if s.startswith("%s.%s(" % (api.prefix, name))]
                self.warnings.append("%s: %s" % (word, "cannot be exposed to C, " + reasons[0]
                                                 if reasons else "no such method in C++"))

    # -- answers for the Translator -------------------------------------------
    def problem(self, message):
        self.problems.append(message)

    def object(self, name):
        while name in self.project.macros and name not in self.object_apis:
            alias = self.project.macros[name]
            if alias == name or not re.match(r"[A-Za-z_]\w*$", alias):
                return None
            name = alias
        if name in self.object_apis:
            return Value(self.object_apis[name][0], 0, name)
        return None

    def type(self, name):
        return self.class_names.get(name)

    def is_type(self, name):
        return name in self.project.types or name in self.scope.types or \
            name in self.index.types

    def is_object_class(self, cls):
        """Is this a real C++ class, not a plain struct C can handle by itself?"""
        return cls in self.mapper.records and not self.mapper.bodies.get(cls)

    def needs_size(self, cls):
        if self.is_object_class(cls):
            self.sized.add(cls)

    def owns_resources(self, cls):
        """True if copying the bytes of an object is not a valid copy."""
        def check(decl, depth=0):
            for c in decl.get_children():
                if c.kind == CK.DESTRUCTOR or \
                        c.kind == CK.CONSTRUCTOR and c.is_copy_constructor():
                    return True
                if c.kind in (CK.FIELD_DECL, CK.CXX_BASE_SPECIFIER) and depth < 8:
                    inner = canonical_record(c.type)
                    if inner is not None and check(inner, depth + 1):
                        return True
            return False
        return self.is_object_class(cls) and check(self.mapper.records[cls])

    def constant(self, name):
        """Value of a 'const int' variable, which C++ accepts as a constant but C does not."""
        return self.project.expand(name) if name in self.project.const_variables else None

    def define(self, name, cls, dims, args, elements=False):
        """A C file defines a C++ object at file scope."""
        self.project.names.discard(name)
        self.project.constants.pop(name, None)
        spelling = self.mapper.records[cls].type.get_canonical().spelling
        spec = (spelling, self.project.expand(args), self.project.expand(dims), elements)
        self.native.add(name)
        if self.declared.get(name) != spec:
            self.declared[name] = spec
            self.incomplete = True
        if dims:
            self.needs_size(cls)

    def is_class_template(self, name):
        return name in self.index.class_templates and name not in self.project.names

    def template_alias(self, spelling):
        """The C name for a type like 'Ring<int, 4>'."""
        spelling = self.project.expand(spelling)
        name = record_name(spelling)
        if name not in self.template_aliases:
            self.template_aliases[name] = spelling
            self.wanted.add(name)
            self.incomplete = True
        return name

    def canonical(self, text):
        """One spelling for a C or C++ type: 'byte' -> 'unsigned char'."""
        match = re.match(r"(const )?(?:struct |enum |union )?([\w ]+?)\s*((?:\*\s*)*)$", text)
        if not match:
            return text
        base = match.group(2)
        if base in self.class_names:
            base = self.class_names[base]
        elif base in self.index.types and base not in self.project.types and \
                self.index.types[base].get_canonical().kind in ARITHMETIC:
            base = self.index.types[base].get_canonical().spelling
        else:
            words = sorted(base.split())
            if set(words) <= {"unsigned", "signed", "long", "short", "int", "char"}:
                size = " ".join(w for w in words if w in ("long", "short", "char"))
                sign = "unsigned " if "unsigned" in words else \
                    "signed " if "signed" in words and size == "char" else ""
                base = sign + (size or "int")
        stars = match.group(3).replace(" ", "")
        return (match.group(1) or "") + base + (" " + stars if stars else "")

    def own_functions(self, path, name):
        """The functions called name that the C file at path can call, one per overload."""
        found = OrderedDict()
        for other, functions in self.own.items():
            for f in functions:
                if f.name == name and (other == path or not f.static):
                    known = found.get(f.key)
                    if known is None or f.params and f.needed() < known.needed():
                        found[f.key] = f
        return list(found.values())

    def variable_type(self, name):
        """C++ type of a variable that another C file or header defines."""
        if name in self.project.const_variables or name in self.declared:
            return None
        return self.project.variables.get(name)

    def dispatch(self, options, arguments):
        """C expression calling one of [(function, parameter types)] for the arguments."""
        variants = []
        for name, types in options:
            v = Variant(name, [Mapped(self.canonical(t)) for t in types], None, "")
            v.c_name = name
            variants.append(v)
        chosen = self._select(variants, 0, len(arguments)).replace("\\\n    ", "")
        chosen = re.sub(r"_Generic\(\(a(\d+)\)", lambda m: "_Generic((%s)" % arguments[
            int(m.group(1))], chosen)
        return "%s(%s)" % (chosen, ", ".join(arguments))

    def quietly(self, action):
        """Run action without keeping the problems it reports."""
        count = len(self.problems)
        result = action()
        del self.problems[count:]
        return result

    def _probe_call(self, code, variables, place):
        """The type of a C++ expression; None if it is not known yet or not valid."""
        key = ("call", code, tuple(variables))
        parameters = ", ".join("cbridge_type<%s> &%s" % (type_, name) for name, type_ in variables)
        defines, undefines = self.project.macro_lines(code)
        n = self.request(key, lambda n: defines + [
            "auto cbridge_probe_x%d(%s) -> decltype((%s));" % (n, parameters, code)] + undefines)
        if n is None:
            return None
        first, last = self.request_lines[key]
        for d in errors(self.tu):
            if d.location.file and d.location.file.name == PROBE_FILE and \
                    first <= d.location.line <= last:
                if place:
                    self.problem("%s: %s" % (place, d.spelling))
                return None
        probe = self.index.probe.get("cbridge_probe_x%d" % n)
        return probe.result_type if probe is not None else None

    def type_of(self, code, variables):
        """C type of a C++ expression with a number or text as its value, or None."""
        t = self._probe_call(self.project.expand(code, [v[0] for v in variables]),
                             [(v[0], self.project.expand(v[1])) for v in variables], None)
        if t is None:
            return None
        ct = t.get_canonical()
        if ct.kind in REFERENCES:
            ct = ct.get_pointee().get_canonical()
        if ct.kind in ARITHMETIC:
            return re.sub(r"\b(?:const|volatile) ", "", ct.spelling)
        if ct.kind == TK.POINTER and ct.get_pointee().get_canonical().kind in ARITHMETIC:
            return ct.spelling
        return None

    def evaluate(self, code, variables, alone, place):
        """Make a C function running a C++ expression. variables: [(name, C++ type)].
        Returns (function, Value or None, kind) or None. kind: 'value'; 'pointer' to the
        result; 'object': the same, and the first argument says where to make it."""
        code = self.project.expand(code, [name for name, _ in variables])
        variables = [(name, self.project.expand(type_)) for name, type_ in variables]
        t = self._probe_call(code, variables, place)
        if t is None:
            return None
        key = (code, tuple(variables), alone)
        call = self.calls.get(key)
        if call is None:
            call = self.calls[key] = Call("cbridge_call_%d" % len(self.calls), code, variables,
                                          alone, self.project.macro_lines(code))
            self.incomplete = True
        try:
            self._map_call(call, t)
        except Unsupported as exc:
            self.problem("%s: cannot be used in C, %s" % (place, exc))
            return None
        if call.cls:
            self.mentioned.add(call.cls)
        return call.name, Value(call.cls, call.pointers) if call.cls else None, call.kind

    def _map_call(self, call, t):
        ct = t.get_canonical()
        call.kind, call.cls, call.pointers, call.spelling = "value", None, 0, None
        reference = ct.kind in REFERENCES
        target = ct.get_pointee().get_canonical() if reference else ct
        if call.alone or target.kind == TK.VOID:
            call.result = Mapped("void")
        elif target.kind == TK.RECORD:
            spelling = re.sub(r"\bconst ", "", target.spelling)
            if record_name(spelling) == "StringSumHelper":  # only exists inside 'a + b'
                target = self.index.types["String"].get_canonical() if "String" in \
                    self.index.types else target
                self.wanted.add("String")
                spelling, reference = target.spelling, False
            call.cls = self.mapper.record(target)
            if ct.kind == TK.LVALUEREFERENCE and reference:
                call.kind = "pointer"
                call.result = Mapped("%s%s *" % ("const " if target.is_const_qualified() else "",
                                                 call.cls), "%s *" % target.spelling, ret="&({})")
            elif self.mapper.bodies.get(call.cls):
                call.kind = "pointer"
                self.mapper.keep_ids += 1
                call.result = Mapped(call.cls + " *", spelling + " *",
                                     ret="cbridge_keep<%d>({})" % self.mapper.keep_ids)
            else:
                call.kind, call.spelling = "object", spelling
                call.result = Mapped(call.cls + " *", spelling + " *",
                                     ret="new (cbridge_out, cbridge_place()) %s({})" % spelling)
        else:
            call.result = self.mapper.value(target)
            match = re.match(r"(?:const )?(\w+) ((?:\* ?)+)$", call.result.c)
            if match and match.group(1) not in C_ARITHMETIC and match.group(1) in self.mapper.records:
                call.cls, call.pointers = match.group(1), match.group(2).count("*")

    def _call_types(self):
        """Describe the calls again, for the current TypeMapper."""
        for (code, variables, _), call in self.calls.items():
            probe = self.request(("call", code, variables), lambda n: [])
            found = self.index.probe.get("cbridge_probe_x%s" % probe)
            if found is not None:
                try:
                    self._map_call(call, found.result_type)
                except Unsupported:
                    pass

    def _member_api(self, value):
        if value.name:
            return self.object_apis[value.name][1]
        if value.cls not in self.class_apis:
            self.mentioned.add(value.cls)
        return self.class_apis.get(value.cls)

    @staticmethod
    def _member(function, group, setter=None):
        """Describe a group of overloads for the Translator."""
        result, value = group[0].result, None
        match = re.match(r"(?:const )?(\w+) ((?:\* ?)+)$", result.c)
        if result.text:
            value = Value("String", text=True)
        elif match and match.group(1) not in C_ARITHMETIC:
            value = Value(match.group(1), match.group(2).count("*") - result.reference)

        def parameter(i, count):
            params = [v.params[i] for v in group if len(v.params) == count and i < count]
            classes = {m.group(1) for m in (re.match(r"(?:const )?(\w+) \*$", p.c)
                                            for p in params) if m}
            return classes, bool(params) and all(p.reference for p in params)

        counts = {len(v.params) for v in group}
        return Member(function, value, result.reference, setter, parameter,
                      "cbridge_keep" in result.ret,
                      None if any(isinstance(v, PrintfVariant) for v in group) else counts)

    def constructor(self, cls):
        api = self._member_api(Value(cls))
        group = api.groups.get("new") if api else None
        return self._member(cls + "_new", group) if group else None

    def function(self, name):
        group = self.function_groups.get(name)
        if not group or name in self.project.names:
            return None
        return self._member(name, group)

    def has_field(self, cls, name):
        """Can C use this member of a plain struct by itself?"""
        return bool(self.mapper.bodies.get(cls)) and any(
            c.kind == CK.FIELD_DECL and c.spelling == name or c.is_anonymous()
            for c in self.mapper.records[cls].get_children())

    def is_only_cpp(self, name, arguments):
        """Is this a C++ function that has no C version for these arguments (Values)?"""
        if name in self.project.names or name in self.scope.functions or \
                name in self.scope.macros or name in self.index.macros:
            return False
        group = self.function_groups.get(name)
        if name in self.index.templates and (not group or any(arguments)):
            return True
        return bool(group) and len(arguments) not in {len(v.params) for v in group}

    def macro_needs_cpp(self, name):
        """Is this a macro of the C files whose value is made with objects?"""
        text = self.project.function_macros.get(name, self.project.macros.get(name))
        if text is None or ";" in text or "{" in text:
            return False
        if name in self.project.function_macros:
            text = text.split(")", 1)[1]
        words = re.findall(r"[A-Za-z_]\w*(?= ?\()", text)
        return any(self.is_object_class(self.class_names.get(w)) for w in words)

    def base(self, value, classes):
        """Function converting an object to the base class a parameter wants, if needed."""
        if value.cls in classes:
            return None
        api = self._member_api(value)
        for cls in sorted(classes):
            if api and "as_" + cls in api.groups:
                return "%s_as_%s" % (api.prefix, cls)
        return None

    def method(self, value, name, optional=False):
        api = self._member_api(value)
        if api is None:
            return None
        function = "%s_%s" % (api.prefix, name)
        if name in api.groups:
            return self._member(function, api.groups[name])
        if value.name and self._wraps_method(api, name):
            return Member(function)
        if not optional and not self.mapper.bodies.get(value.cls):
            reasons = [s.split(": ", 1)[1] for s in self.skipped
                       if s.startswith("%s.%s(" % (api.prefix, name))]
            self.problem("%s.%s(): %s" % (
                value.name or value.cls, name, "cannot be exposed to C, " + reasons[0]
                if reasons else "no such method in C++"))
        return None

    def field(self, value, name):
        if self.mapper.bodies.get(value.cls):
            return None  # a plain struct, C can read it itself
        api = self._member_api(value)
        group = api.groups.get(name) if api else None
        if not group or not group[0].field:
            return None
        setter = "set_" + name
        return self._member("%s_%s" % (api.prefix, name), group,
                            "%s_%s" % (api.prefix, setter) if setter in api.groups else None)

    def _translate(self):
        """Update the sources; True if that brought up names that are not handled yet."""
        self.problems = ["%s:%d: %s" % (os.path.basename(path), line, message)
                         for path, lowered in self.lowered.items()
                         for line, message in lowered.problems]
        translators = {path: Translator(self, path).prepare(text)
                       for path, text in self.written.texts.items()}
        self.own = {path: [f for f, _, _ in t.functions] for path, t in translators.items()}
        self.project.names.update(f.name for functions in self.own.values() for f in functions)
        texts = {path: t.translate() for path, t in translators.items()}
        sources = Sources(texts)
        sources.words |= self.mentioned | self.sources.words
        new = sources.words != self.sources.words
        self.sources = sources
        self.wanted |= sources.candidates() | self.mentioned
        return new

    def translated(self):
        """{path: text} of the files that use C++ syntax."""
        problems, out = self.problems, {}
        for path, text in self.originals.items():
            result = Translator(self, path).prepare(Lowered(text).text).translate()
            names = self.exports.get(path, ())
            result += "".join("\n__typeof__(%s) *const cbridge_s_%s = &%s;" % (n, n, n)
                              for n in names) + "\n" * bool(names)
            if result != text:
                out[path] = result
        for path in self.own_includes:  # for C, the generated header replaces it
            out[path] = '#include "cbridge.h"\n'
        self.problems = problems
        return out

    def c_only(self):
        """Files that call generated functions by name, which C++ does not know."""
        names = {"%s_%s" % (api.prefix, name) for api in self.apis if api.prefix
                 for name in api.groups}
        return {path for path, text in self.originals.items()
                if Sources({path: text}).words & names}

    def _storage_lines(self):
        """Classes whose objects exist in C code: right size, hidden content."""
        lines = []
        for cls in self.mapper.order:
            if cls in self.sized and self.is_object_class(cls):
                t = self.mapper.records[cls].type
                if t.get_size() > 0:
                    lines.append("struct %s { _Alignas(%d) unsigned char cbridge_bytes[%d]; };"
                                 % (cls, t.get_align(), t.get_size()))
                    self.layouts[cls] = t.get_size()
                    if cls + "_cbridge_slot_use" in self.sources.words:
                        lines.append("typedef struct { unsigned char live; %s value; } "
                                     "%s_cbridge_slot;" % (cls, cls))
        return lines

    # -- output -----------------------------------------------------------
    def _build(self):
        self.mapper = TypeMapper(self.scope.types, self.opaque)
        self.skipped, self.warnings, self.used_names = [], [], set()
        self.reserved = self.project.names | self.scope.names | self.scope.macros
        self.objects = self._objects()
        object_header, object_cpp = [], []
        for name, found in self.objects.items():
            self._emit_object(name, found, object_header, object_cpp)
        apis = [self._class_api(name, found[0], found[1], False)
                for name, found in self.objects.items()
                if name not in self.declared or not self.declared[name][2]]
        self.apis_by_name, aliases = set(), []
        self.object_apis = {}  # object -> (class, Api)
        self.class_apis = {}   # class -> Api
        self.class_names = {}  # any C name of a class -> class
        for api in apis:
            try:
                self.object_apis[api.prefix] = (self.mapper.record(self.objects[api.prefix][0]), api)
            except Unsupported:
                pass
        for name in sorted(self.index.types):
            t = self.index.types[name]
            if name in self.objects or name in self.project.names or \
                    t.get_canonical().kind != TK.RECORD or \
                    t.get_canonical().spelling.startswith("std::") or not canonical_record(t).is_definition() or \
                    not any(w == name or w.startswith(name + "_") for w in self.sources.words):
                if (name in self.written.words or name in self.template_aliases) and t.get_canonical().kind == TK.RECORD and \
                        t.get_canonical().get_num_template_arguments() > 0:
                    # a name for a template like 'Ring<int, 4>': make the compiler expand it
                    self.request(("expand", name), lambda n: [
                        "enum { cbridge_probe_s%d = sizeof(%s) };" % (n, t.get_canonical().spelling)])
                continue
            try:
                c_name = self.mapper.record(t)
                # the translator uses the name of the class, people may use another one
                if c_name not in self.class_apis:
                    self.class_apis[c_name] = self._class_api(c_name, t, "(*self)", True)
                    apis.append(self.class_apis[c_name])
                if c_name != name and any(w.startswith(name + "_") for w in self.written.words):
                    apis.append(self._class_api(name, t, "(*self)", True))
            except Unsupported:
                continue
            self.class_names[name] = self.class_names[c_name] = c_name
            self.apis_by_name.add(name)
            if c_name != name and name not in self.scope.types:
                aliases.append("typedef %s %s;" % (c_name, name))
        self.forwarded = {}
        method_macros = []
        for api in apis:
            lines = self._method_macros(api)
            method_macros += lines
            self.forwarded.update((re.match(r"#define (\w+)", l).group(1), l) for l in lines)
        functions = self._functions()
        self.function_groups, self.apis = functions.groups, apis
        constant_header, constant_cpp = [], []
        macro_lines = self._constants(constant_header, constant_cpp)
        self._warn_unknown(apis)
        self._call_types()
        return (apis, functions, object_header, object_cpp, aliases, method_macros,
                constant_header, constant_cpp, macro_lines)

    def _header(self, built):
        (apis, functions, object_header, _, aliases, method_macros,
         constant_header, _, macro_lines) = built
        h = ["/* GENERATED by cbridge. Do not edit; regenerated on every build. */",
             "#ifndef CBRIDGE_H", "#define CBRIDGE_H", "", "#include <Arduino.h>"]
        h += ["#include <%s>" % i for i in self.c_includes]
        h += ["", "#ifdef __cplusplus", "/* C++ code uses the real API. */"]
        h += ["#include <%s>" % i for i in self.shims + self.own_includes]
        h += ["extern %s %s;" % (spec[0], name) for name, spec in self.declared.items()
              if name not in self.native]
        h += ["/* for editors that read the C files as C++ */",
              "#define CBRIDGE(...) struct cbridge_decl",
              '#define CBRIDGE_EXPR(ret, name, params, ...) extern "C" ret name params']
        h += ["#else", "#include <stdbool.h>", "#include <stddef.h>", "#include <stdint.h>",
              "#include <stdlib.h>" if "malloc" in self.sources.words else "",
              "/* CBRIDGE(Type, name, args...): the C++ object 'Type name(args...)' */",
              "#define CBRIDGE(...) struct cbridge_decl",
              "/* CBRIDGE_EXPR(type, name, (params), C++ expression): a C function running it */",
              "#define CBRIDGE_EXPR(ret, name, params, ...) ret name params", ""]
        h += self.mapper.record_lines() + aliases
        h.append("typedef struct { void *first; size_t count; } cbridge_array;")
        h += [line for _, line, _ in self.mapper.typedefs.values()]
        h += self.mapper.body_lines() + self._storage_lines()
        h += constant_header + object_header
        h += [call.signature() + ";" for call in self.calls.values()] + [""]
        macros = []
        for api in apis + [functions]:
            if not api.groups:
                continue
            h.append("/* %s */" % (api.prefix or "functions"))
            for name, group in api.groups.items():
                base = "%s_%s" % (api.prefix, name) if api.prefix else name
                h += [v.signature() + ";" for v in group]
                if len(group) > 1:
                    macros.append(self._dispatch(base if api.prefix else "cbridge_" + base, group))
                if not api.prefix:
                    macros.append("#undef %s\n#define %s(...) cbridge_%s(__VA_ARGS__)"
                                  % (name, name, name))
            h.append("")
        count = MAX_DISPATCH_ARGS
        h += ["/* Overloads and default arguments: call name(...) with any valid argument",
              "   count; the type suffixed functions above are also callable. */",
              "#define CBRIDGE_CAT_(a, b) a##b",
              "#define CBRIDGE_CAT(a, b) CBRIDGE_CAT_(a, b)",
              "#define CBRIDGE_NARGS_(%s, N, ...) N" % ", ".join("_%d" % i for i in range(count + 1)),
              "#define CBRIDGE_NARGS(...) CBRIDGE_NARGS_(0, ##__VA_ARGS__, %s)"
              % ", ".join(str(i) for i in range(count, -1, -1)), ""]
        h += macros + method_macros + macro_lines
        h += ["#endif /* __cplusplus */", "#endif /* CBRIDGE_H */", ""]
        return "\n".join(h)

    def _c_globals(self, header):
        """C++ declarations of the C variables and functions that CBRIDGE(...) uses."""
        texts = [spec[1] + " " + spec[2] for spec in self.declared.values()]
        texts += [self.project.expand(e[3]) for e in self.sources.expressions]
        texts += [strip_code(code) for _, _, code in self.own_classes]
        words = {w for t in texts for w in re.findall(r"[A-Za-z_]\w*", t)} & self.project.names
        if not words:
            return []
        lines, found = [], set()
        wrapped = self._wrap_functions(words, lines)
        unsaved = [(os.path.join(STUB_DIR, "cbridge.h"), header)]
        unsaved += [(os.path.join(STUB_DIR, s), '#include "cbridge.h"\n') for s in self.shims]
        unsaved += [(path, '#include "cbridge.h"\n') for path in self.cpp_headers]
        for path, text in self.sources.texts.items():
            tu = parse_text(path, text, ["-I", STUB_DIR] + c_args(self.args), unsaved)
            for c in tu.cursor.get_children():
                if c.spelling not in words or c.spelling in found or \
                        c.spelling in self.project.const_variables or \
                        c.spelling in wrapped or \
                        c.kind not in (CK.VAR_DECL, CK.FUNCTION_DECL) or \
                        c.location.file is None or c.location.file.name != path:
                    continue
                found.add(c.spelling)
                spelling = re.sub(r"\b_Bool\b", "bool", c.type.get_canonical().spelling)
                lines += self.project.type_lines(spelling)
                lines.append("using cbridge_t_%s = %s;" % (c.spelling, spelling))
                if c.storage_class == ci.StorageClass.STATIC:  # its file exports a pointer
                    self.exports.setdefault(path, []).append(c.spelling)
                    lines += ['extern "C" { extern cbridge_t_%s *const cbridge_s_%s; }'
                              % (c.spelling, c.spelling),
                              "static cbridge_t_%s &%s = *cbridge_s_%s;" % ((c.spelling,) * 3)]
                else:
                    lines.append('extern "C" { extern cbridge_t_%s %s; }' % (c.spelling, c.spelling))
        return lines

    def _wrap_functions(self, words, lines):
        """C++ versions of the C files' functions that take or return objects, which are
        different in C (see Translator). Returns the names."""
        names = set()
        for path, functions in self.own.items():
            translator = Translator(self, path)
            done = set()
            for f in functions:
                changed = f.params and any(p.reference or translator._is_object(p) for p in f.params)
                several = len(self.own_functions(path, f.name)) > 1
                if f.name not in words or f.params is None or f.key in done or not (
                        changed or several or f.result.reference or translator._is_object(f.result)):
                    continue
                done.add(f.key)
                names.add(f.name)
                name = translator._c_name(f)
                if name in {n for exported in self.exports.values() for n in exported}:
                    continue
                self.exports.setdefault(path, []).append(name)
                types, parts, arguments = [], [], []
                for i, p in enumerate(f.params):
                    const = "const " if p.const and not p.pointers else ""
                    pointer = p.reference or translator._is_object(p)
                    types.append("%s%s%s" % ("const " if translator._is_object(p) else const, p.type,
                                             " *" if pointer else ""))
                    parts.append("%s%s %sa%d%s" % (const, p.type, "&" * p.reference, i, " = " +
                                                   p.default if p.default else ""))
                    arguments.append("%sa%d" % ("&" * pointer, i))
                result, call = f.result.type, "cbridge_s_%s(%s)"
                head = ("const " if f.result.const and not f.result.pointers else "") + result
                if translator._is_object(f.result):
                    types.insert(0, result + " *")
                    arguments.insert(0, "r.place()")
                    call = "cbridge_result<%s> r; return *%s" % (result, call)
                elif f.result.reference:
                    call, head = "return *" + call, head + " &"
                elif result != "void":
                    call = "return " + call
                pointer = head.replace("&", "*") if f.result.reference else \
                    result + " *" if translator._is_object(f.result) else head
                lines.append('extern "C" { extern %s (*const cbridge_s_%s)(%s); }' % (
                    pointer, name, ", ".join(types)))
                lines.append("static inline %s %s(%s) { %s; }" % (
                    head, f.name, ", ".join(parts), call % (name, ", ".join(arguments))))
        return names

    def _cpp(self, built, header):
        apis, functions, _, object_cpp, _, _, _, constant_cpp, _ = built
        c = ["// GENERATED by cbridge. Do not edit; regenerated on every build.",
             "#include <Arduino.h>"]
        c += ["#include <%s>" % inc for inc in self.includes]
        c += ["#include <stdarg.h>", "#include <stdio.h>", "#include <stdlib.h>", "",
              "template <class F> using cbridge_ptr = F *;"]
        c += [line for _, _, line in self.mapper.typedefs.values()]
        own = {m for _, _, code in self.own_classes
               for m in re.findall(r"\b(?:class|struct)\s+(\w+)", code)}
        c += ["", CPP_HELPERS]
        c += list(OrderedDict.fromkeys(self._own_code() + self._c_globals(header)))
        c += ["extern %s %s%s;" % (spec[0], name, spec[2]) for name, spec in self.declared.items()
              if self.own_classes and not own & set(re.findall(r"\w+", spec[0]))]
        for path, line, code in self.own_classes:
            c += ['#line %d "%s"' % (line, path.replace("\\", "/")), code]
        if self.own_classes:
            c.append('#line 1 "cbridge.cpp"')
        c += ["typedef %s %s;" % (cpp, name) for name, cpp in self.template_aliases.items()]
        c += object_cpp + constant_cpp
        c += ["", 'extern "C" {']
        for api in apis + [functions]:
            for name, group in api.groups.items():
                base = "%s_%s" % (api.prefix, name) if api.prefix else name
                for v in group:
                    if self._used(base, v):
                        c += ["%s {" % v.signature(cpp=True), "    %s" % v.body(), "}"]
        c.append("}")
        for call in self.calls.values():
            c += call.definition()
        for ret, name, params, expr, _ in self.sources.expressions:
            # a non-void expression must not be returned from a void function
            body = "(void)(%s);" if ret == "void" else "return %s;"
            c.append('extern "C" %s %s%s { %s }'
                     % (ret, name, params, body % self.project.expand(expr)))
        if self._entry_needed():
            c += ["",
                  "// Lets C code define plain setup()/loop(). The asm labels bind to the",
                  "// unmangled C symbols; the C++ setup()/loop() the Arduino core calls",
                  "// are separate (mangled) functions that forward to them.",
                  'extern "C" void cbridge_user_setup(void) __asm__("setup");',
                  'extern "C" void cbridge_user_loop(void) __asm__("loop");',
                  "void setup() { cbridge_user_setup(); }",
                  "void loop() { cbridge_user_loop(); }"]
        for name in self.mapper.order:
            size = self.layouts.get(name)
            if size:
                c.append("static_assert(sizeof(%s) == %d, \"cbridge: layout of %s\");"
                         % (self.mapper.records[name].type.get_canonical().spelling, size, name))
        c.append("")
        return "\n".join(c)

    def _check_layouts(self, header):
        """Names of mirrored structs whose C layout differs from the C++ one."""
        tu = parse_text("cbridge_layout.c", header, c_args(self.args))
        c_structs = {c.spelling: c for c in tu.cursor.get_children()
                     if c.kind in RECORDS and c.is_definition()}
        bad = set()

        def offsets(cursor):
            return [(f.spelling, cursor.type.get_offset(f.spelling))
                    for f in cursor.get_children() if f.kind == CK.FIELD_DECL and f.spelling]

        for name in self.mapper.order:
            if not self.mapper.bodies[name]:
                continue
            real, copy = self.mapper.records[name], c_structs.get(name)
            if copy is None or copy.type.get_size() != real.type.get_size() or \
                    copy.type.get_align() != real.type.get_align() or \
                    offsets(copy) != offsets(real):
                bad.add(name)
            else:
                self.layouts[name] = real.type.get_size()
        return bad

    def generate(self):
        """Return (header_text, cpp_text, skipped_text)."""
        self.wanted = self.sources.candidates() | set(self.declared)
        self.layouts = {}
        for _ in range(MAX_PASSES):
            self.incomplete = False
            self._parse()
            built = self._build()
            if self._translate() or self.incomplete:
                continue
            built = self._build()  # with what the last translation asked for
            header = self._header(built)
            bad = self._check_layouts(header)
            if not bad:
                break
            self.opaque |= bad
        else:
            raise RuntimeError("cbridge: cannot make sense of the C files (no stable result)")
        self.warnings += list(OrderedDict.fromkeys(self.problems))
        cpp = self._cpp(built, header)
        return header, cpp, "\n".join(sorted(set(self.skipped))) + "\n"


def write_if_changed(path, text):
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            if f.read() == text:
                return False
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    return True
