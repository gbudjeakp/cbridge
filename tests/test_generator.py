"""Generator tests. They use a small fake Arduino core, so no PlatformIO is needed.

Run from the repo root:  python3 -m unittest discover tests -v
Requires: pip install libclang, plus a C and C++ compiler on PATH (clang or gcc).
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import cbridge_core  # noqa: E402
from cbridge_scan import Sources  # noqa: E402

FAKE = os.path.join(HERE, "fake")
ARGS = ["-I", FAKE, "-std=gnu++17"]
MAIN = "/project/src/main.c"

# Every line appends to stdout; EXPECTED is what the C++ side must have received.
SKETCH = r"""
#include <Arduino.h>
#include <Gadget.h>
#include "cbridge.h"

#define PIN 2
enum { KIND = GADGET_KIND };
const int COUNT = 4;
char keys[2] = {1, 2};
byte pins[2] = {10, 20};

CBRIDGE(Gadget, plain);
CBRIDGE(Gadget, sensor, PIN, KIND);   // CBRIDGE(Nope, ignored) in a comment
CBRIDGE(Grid, grid, keys, pins, COUNT, &Serial);
CBRIDGE(Ring<int, 4>, ring);
CBRIDGE(tools::Helper, helper);
CBRIDGE_EXPR(int, sensor_int_size, (void), sensor.size<int>());
CBRIDGE_EXPR(void, set_last, (int v), sensor.last = v);

static const uint32_t frames[2][4] = {{0, 0, 0, 66}, {1, 1, 1, 66}};
static void on_number(int n) { Serial_print(n); }
static void on_reading(const Reading *r) { Serial_print(r->value); }

void setup(void) {
    Serial_begin(9600);
    Serial_print("text;");
    Serial_print((char)'c');
    Serial_print(42);
    Serial_print((short)43);
    Serial_print(44UL);
    Serial_print(1.5f);
    Serial_print(3.14159, 4);
    Serial_print(Serial_readString());
    Serial_printf("<%d %s>", 7, "seven");
    Serial_println("");

    Serial_print(sensor_begin());
    sensor_play();           Serial_print(sensor_last());
    sensor_play(true);       Serial_print(sensor_last());
    sensor_order(MSB);       Serial_print(sensor_last());
    sensor_loadAll(frames);  Serial_print(sensor_last());
    sensor_twin(1);          Serial_print(sensor_last());
    sensor_mix("a", 1);      Serial_print(sensor_last());
    sensor_mix("a", "b");    Serial_print(sensor_last());
    set_last(66);            Serial_print(sensor_last());
    sensor_set_last(77);     Serial_print(sensor_last());
    Serial_print(sensor_mode() == Mode_On);
    Serial_print(sensor_version());
    Serial_print(sensor_int_size());
    Serial_println("");

    sensor_setCallback(on_number);
    sensor_route("/A", on_number);
    sensor_onEvent(on_reading);
    Serial_print(sensor_label());
    sensor_setLabel("new");  Serial_print(sensor_name());
    Reading r;
    sensor_read(&r);
    Serial_print(r.value);
    Serial_print(r.low);
    Serial_print((int)r.flag);
    Serial_print(sensor_reading()->high);
    Serial_println("");

    Address *a = Address_new(1, 2);
    sensor_join(a, Serial_as_Print());
    Serial_print(sensor_last());
    Address_delete(a);
    Serial_print(Address_total(sensor_address()));
    Serial_print(Gadget_begin(&sensor));
    Serial_print(Gadget_begin(sensor_self()));
    Gadget *g = Gadget_new(1, 5);
    Serial_print(Gadget_begin(g));
    Gadget_play(g);
    Gadget_play(g, true);
    Serial_print(Gadget_last(g));
    Gadget_delete(g);
    Serial_print(plain_begin());
    Serial_println("");

    Serial_print(grid_check());
    ring_push(8);
    Serial_print(ring_at());
    Serial_print(ring_at(0));
    Serial_print(ring_capacity());
    Serial_print(ring_first());
    Serial_print(helper_three());
    Serial_print(tools_twice(21));
    Serial_print((int)scale(6, 7));
    Serial_print(scale(1.5, 2));
    Serial_println("");

    switch (GADGET_ADDRESS + 0) { case GADGET_ADDRESS: Serial_print(GADGET_ADDRESS); }
    Serial_print(GADGET_FONT[2]);
    Serial_print(GADGET_FAST);
    tone(3, 440);
    tone(3, 440, 200);
    Serial_print((int)(random(10) + random(1, 5)));
    Serial_println("");
}

void loop(void) { delay(10); }
"""

EXPECTED = """\
u9600;text;ci42;i43;u44;d1.50;d3.1416;typed;<7 seven>
i211;i1;i2;i11;i33;i21;i1;i2;i66;i77;i1;i9;i4;
i5;i65;d1.50;labelnewd1.50;i1;i3;i2;
joined;i3;i42;i211;i211;i105;i2;i0;
i26;i8;i8;i4;i7;i3;i42;i42;d3.00;
i39;i7;i12;tone440/0;tone440/200;i16;
"""

# C++ syntax. Built as C through cbridge and as C++, this must print the same.
NATIVE = r"""
#include <Arduino.h>
#include <Gadget.h>
#include <cbridge.h>
#include "extra.h"

#define PIN 2
#define OUT Serial

int numbers[2] = {3, 4};
char keys[2] = {1, 2};
byte pins[2] = {10, 20};

Gadget sensor(PIN, GADGET_KIND), plain;
Gadget fromValue = Gadget(1, 2);
Gadget pair[2];
Grid grid(keys, pins, 4, &Serial);
Clock rtc;
tools::Helper helper;
SmallRing ring;
const Address fixed(20, 3);

static int total(const Address *a) { return a->total(); }
static int twice(Address a) { return 2 * a.total(); }

static void lifetimes(void) {
    Tracker a(1), b;
    Tracker c = a;
    b = c;
    if (a.number() == 1) {
        Tracker inner(9);
        if (inner) Serial.print("big;");
        if (!a) Serial.print("small;");
    }
    Guard guard(3), other = guard;
    other.n = guard.n + 1;
    Tracker *p = new Tracker(50);
    Serial.print(p->number());
    delete p;
    for (int i = 0; i < 2; i++) { Tracker t(i); if (i) break; }
}

static void strings(void) {
    String s = Serial.readString();
    String t("abc");
    Serial.print(s);
    if (s == "typed;") Serial.print("same;");
    if (s != "x" && t == "abc") Serial.print("other;");
    t += "def";
    Serial.print(t);
    Serial.print((int)t.length());
    Serial.print((int)Serial.readString().length());
    s = "changed";
    Serial.print(s);
    s = t;
    Serial.print(s.c_str());
    sensor.setLabel(t);
    Serial.print(sensor.name);
    Serial.print(sensor.name.equals("abcdef"));
}

void setup(void) {
    Serial.begin(9600);
    while (!Serial) { }
    OUT.print('c');
    Serial.print("a, (b);");  // Serial.print("comment")
    Serial.print(42, /* x, */
                 2 + 1);
    Serial.println("");

    Serial.print(sensor.begin());
    sensor.play(true);
    Serial.print(sensor.last);
    sensor.last = sensor.last + 5;
    Serial.print(sensor.last);
    Serial.print(sensor.reading.value);
    Serial.print((int)sensor.mode() == (int)Mode::On);
    Serial.print(Gadget::version());
    Serial.print(fromValue.begin());
    Serial.print(pair[1].begin());
    pair[numbers[0] - 3].play();
    Serial.print(pair[0].last);
    Serial.print(sensor.self().self().begin());
    Serial.print(grid.check());
    ring.push(6);
    Serial.print(ring.at(0));
    Serial.print(helper.three());
    Serial.print(tools::twice(21));
    Serial.print(fixed.total());
    Serial.print(int(2.75));
    Serial.println("");

    Address now = rtc.now();
    Serial.print(now.total());
    Serial.print(rtc.now().total());
    now = rtc.now();
    Serial.print(now.total());
    rtc.adjust(Address(40, 2));
    Serial.print(rtc.now().total());
    rtc.adjust(now);
    Address many[1] = {now};
    Serial.print(many[0].total());
    Serial.print(total(&now));
    Serial.print(twice(now));
    Serial.print(twice(rtc.now()));
    Serial.print(rtc.same(now, Address(3, 30)));
    sensor.join(now, &Serial);
    sensor.join(Address(1, 1), &OUT);
    Serial.print(sensor.last);
    int a; float f;
    rtc.measure(a, f);
    Serial.print(a);
    Serial.print(f);
    Reading r;
    sensor.read(r);
    Serial.print(r.value);
    rtc.drive<int, 5>(numbers, 2);
    Serial.print(rtc.zone(Clock::Local));
    Gadget *g = new Gadget(3, 4), *list[2] = {g, &sensor};
    Serial.print(g->begin());
    Serial.print(list[1]->begin());
    list[0]->last = 8;
    Serial.print(g->last);
    delete g;
    Serial.println("");

    strings();
    Serial.println("");
    lifetimes();
    Serial.println("");
    later();
}

void loop(void) { delay(10); }
"""
# What C has no syntax for at all.
LIMITS = r"""
#include <Arduino.h>
#include <Gadget.h>
#include <cbridge.h>
#include "helpers.h"

#define BLINKS 3
#define DOUBLE(x) ((x) * SCALE)
#define SCALE 2
const int START = 4;
struct Point { int x, y; };
static int calls = 0;

class Blinker {  // a class in a C file, don't panic
public:
    Blinker(int pin, int n = BLINKS) : pin(pin), count(n) {}
    void update();
    int pin, count;
    static int made;
private:
    int state = START;
};
int Blinker::made = 5;
void Blinker::update() {
    state++;
    calls += state;
    sensor.last = calls;
    note(state);
}

Gadget sensor(1, 2);
Blinker blinker(7);
String names[] = {"ann", "bob"};
String padded[3] = {"x"};
Ring<int, 4> ring;
Ring<byte, START> bytes;
Vec origin(1, 2);

static void show(int n) { Serial.print("int:"); Serial.print(n); }
static void show(double n) { Serial.print("double:"); Serial.print(n); }
static void show(const char *s) { Serial.print("text:"); Serial.print(s); }
static void show(const String &s, int times) { while (times--) Serial.print(s); }
void note(int n) { Serial.print("note"); Serial.print(n); }

String label(int n, String unit = "cm");
String label(int n, String unit) {
    unit += ";";
    if (n < 0) return "none;";
    return String(n) + unit;
}
static String greet(const String &who) { return "hi " + who + ";"; }
static void rename(String &s, int &count, const int &by) { s += "!"; count += by; }
static Gadget *pick(int i) { return i ? &sensor : nullptr; }
static Gadget &chosen(void) { return sensor; }
static Vec add(Vec a, const Vec &b) { return a + b; }
static Vec track(Vec t) { return t; }

static int count_up(void) {
    static Vec total(60);
    static String log = "log";
    log += "+";
    Serial.print(log);
    return total.x();
}

static void arrays(void) {
    Tracker two[2];
    Tracker some[3] = {Tracker(7), 8};
    String words[] = {"a", "b" };
    words[1] = words[0] + words[1] + 'c';
    Serial.print(words[1]);
    Serial.print(two[1].number() + some[1].number());
    for (int n : numbers) Serial.print(n);
    for (auto &w : words) { w += "."; Serial.print(w); }
    for (const String &w : words) Serial.print(w);
}

static void operators(void) {
    int n = 3;
    char c = 'q', text[4] = "t;";
    float f = 1.5;
    struct Point p = {4, 5};
    String s = "n=" + String(n) + ", " + c + text;
    Serial.print(s);
    Serial.print("f=" + String(n + 1) + ";");
    Serial.print(s + "x" + DOUBLE(n) + p.y + numbers[1] + START);
    Serial.print(s[0]);
    s[0] = 'N';
    if (s + "" == s && "N" + String("=") != s) Serial.print("eq;");
    if (n > 2 && s[0] == 'N') Serial.print("N;");
    Vec a(1, 2), b = a * 3 + origin;
    b += a;
    a = b - origin;
    Serial.print(a == b ? "same;" : "different;");
    Serial.print(b[0] + (a + b).x());
    Serial.print((-b).y());
    Out << "n is " << n << ' ' << f;
    int size = sensor.size<int>() + n, mine = rtc.drive<int, 5>(numbers, n);
    Serial.print(size);
    Serial.print(mine);
    String parts[2] = {s.substring(0, 1) + s.substring(2, 3), String("z")};
    Serial.print(parts[0]);
    sensor.mix(s.substring(0, 1).c_str(), s.substring(1, 3).c_str());
    Serial.print(sensor.last);
}

static void functions(void) {
    int n = 2;
    show(1); show(n); show(2.5); show("abc"); show("ab", 2); show('a' == 'a');
    String who = "bob", made = label(4);
    Serial.print(made + label(5, "m") + label(-1));
    Serial.print(label(6).length() == 4);
    Serial.print(greet(who) + greet("you"));
    rename(who, n, 5);
    Serial.print(who);
    Serial.print(n);
    pick(1)->play(true);
    Serial.print(pick(1)->last);
    Serial.print(chosen().begin());
    Vec v = add(Vec(1, 1), origin);
    Serial.print(v.x());
    Vec t = track(Vec(3));
    Serial.print(t.x());
    Serial.print(helper_label("h"));
}

static void deduced(void) {
    auto n = 3;
    auto f = n + 0.5;
    auto now = rtc.now();
    auto *g = &sensor;
    auto s = label(1);
    auto twice = s + s;
    const auto &same = twice;
    Serial.print(n);
    Serial.print(f);
    Serial.print(now.total());
    Serial.print(g->begin());
    Serial.print(twice);
    Serial.print(same.length() == twice.length());
    Serial.print(static_cast<int>(f) + (g == nullptr));
    Serial.print(n > 2 ? 'y' : 'n');
    Serial.print(n > 2 ? n > 5 ? 'a' : 'b' : 'n');
    Serial.print("f" + String(f, 2) + s);
}

static void lambdas(void) {
    sensor.setCallback([](int n) {
        Serial.print("lambda");
        sensor.route("/x", [](int c) { Serial.print(char(c)); });
        Serial.print(n + calls);
    });
    auto bigger = [](int a, int b) { return a > b; };
    Serial.print(bigger(2, 1));
}

void setup(void) {
    Serial.begin(9600);
    blinker.update();
    Serial.print(sensor.last);
    Serial.print(blinker.count + Blinker::made);
    Serial.print(names[1]);
    Serial.print(padded[0] + padded[2]);
    ring.push(6);
    bytes.push(9);
    Serial.print(ring.at(0) + bytes.at(0));
    Serial.println("");
    count_up();
    Serial.print(count_up());
    Serial.println("");
    arrays();
    Serial.println("");
    operators();
    Serial.println("");
    functions();
    Serial.println("");
    deduced();
    Serial.println("");
    lambdas();
    Serial.println("");
}

void loop(void) { delay(10); }
"""
HELPERS = """#pragma once
extern Gadget sensor;
extern int numbers[2];
extern Clock rtc;
void note(int n);
String helper_label(const String &s);
"""
HELPER = """#include <Arduino.h>
#include <Gadget.h>
#include <cbridge.h>
#include "helpers.h"
int numbers[2] = {3, 4};
Clock rtc;
static String twice(String s) { return s + s; }
String helper_label(const String &s) { return twice(s) + ";"; }
"""

EXTRA = """#pragma once
extern Gadget pair[2];
static inline void later(void) { Serial.print(pair[0].last); Address x(1, 2); Serial.print(x.total()); }
"""


def compiler(names):
    for n in names:
        if shutil.which(n):
            return n
    raise unittest.SkipTest("none of %s found" % names)


def bridge_for(text, args=ARGS, strict=True, extra=()):
    return cbridge_core.Bridge(args, Sources({MAIN: text, **dict(extra)}), strict=strict)


class SketchTest(unittest.TestCase):
    """A C program using every supported feature is built for this computer and run."""

    sketch, extra = SKETCH, {}

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.bridge = bridge_for(cls.sketch, extra=cls.extra)
        cls.write(cls.bridge)

    @classmethod
    def write(cls, bridge):
        cls.header, cls.cpp, cls.skipped = bridge.generate()
        files = {"cbridge.h": cls.header, "cbridge.cpp": cls.cpp}
        for path, text in {MAIN: cls.sketch, **cls.extra}.items():
            files[os.path.join("written", os.path.basename(path))] = text
            files[os.path.basename(path)] = bridge.translated().get(path, text)
        for shim in bridge.shims:
            files[os.path.join("shims", shim)] = \
                '#ifdef __cplusplus\n#include_next <%s>\n#else\n#include "cbridge.h"\n#endif\n' % shim
        for name, text in files.items():
            path = os.path.join(cls.tmp, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(text)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _run(self, *command):
        result = subprocess.run(command, capture_output=True, text=True, cwd=self.tmp)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def _cc(self, *args):
        self._run(compiler(["clang", "gcc", "cc"]), "-std=gnu11", "-Wall", "-Werror",
                  "-Wno-unused-const-variable", "-Ishims", "-I", FAKE, "-I.", *args)

    def test_sketch_runs(self):
        cxx = compiler(["clang++", "g++", "c++"])
        self._cc("-c", "main.c", "-o", "main.o")
        for source, obj in (("cbridge.cpp", "gen.o"), (os.path.join(FAKE, "fake.cpp"), "fake.o")):
            flags = ["-DFAKE_C_SETUP"] if sys.platform == "darwin" else []
            self._run(cxx, "-std=gnu++17", "-I", FAKE, "-I.", *flags, "-c", source, "-o", obj)
        # Mach-O symbols carry a leading underscore, so the entry stubs are only linked on ELF
        if sys.platform == "darwin":
            _, cpp, _ = bridge_for(self.sketch, ARGS + ["-DFAKE_C_SETUP"]).generate()
            with open(os.path.join(self.tmp, "gen_darwin.cpp"), "w") as f:
                f.write(cpp)
            self._run(cxx, "-std=gnu++17", "-I", FAKE, "-I.", "-DFAKE_C_SETUP", "-c",
                      "gen_darwin.cpp", "-o", "gen.o")
        self._run(cxx, "main.o", "gen.o", "fake.o", "-o", "sketch")
        self.assertEqual(self._run(os.path.join(self.tmp, "sketch")), EXPECTED)

    def test_only_used_functions_are_defined(self):
        self.assertIn("Serial_available(void);", self.header)
        self.assertNotIn("Serial_available", self.cpp)

    def test_private_members_stay_hidden(self):
        self.assertNotIn("hidden", self.header)

    def test_header_needing_cpp_gets_a_shim(self):
        self.assertEqual(self.bridge.shims, ["Gadget.h"])

    def test_no_warnings(self):
        self.assertEqual(self.bridge.warnings, [])


class NativeSketchTest(SketchTest):
    sketch = NATIVE
    extra = {"/project/src/extra.h": EXTRA}
    contains = "typed;same;other;abcdef"

    def test_sketch_runs(self):
        darwin = ["-DFAKE_C_SETUP"] if sys.platform == "darwin" else []
        cxx = [compiler(["clang++", "g++", "c++"]), "-std=gnu++17", "-Wall", "-Werror",
               "-Wno-unused-const-variable", "-Wno-unused-value", "-Ishims", "-I", FAKE, "-I."] + darwin
        fake = os.path.join(FAKE, "fake.cpp")
        # an editor sees the original files as C++, through the same headers
        files = [os.path.basename(p) for p in (MAIN, *self.extra) if p.endswith(".c")]
        self._run(*cxx, "-x", "c++", *[os.path.join("written", f) for f in files], fake,
                  "-o", "as_cpp")
        expected = self._run(os.path.join(self.tmp, "as_cpp"))
        self.assertIn(self.contains, expected)
        bridge = bridge_for(self.sketch, ARGS + darwin, extra=self.extra)
        self.write(bridge)
        for f in files:
            self._cc("-c", f, "-o", f + ".o")
        self._run(*cxx, *[f + ".o" for f in files], "cbridge.cpp", fake, "-o", "as_c")
        self.assertEqual(self._run(os.path.join(self.tmp, "as_c")), expected)

    def test_line_numbers_stay(self):
        translated = self.bridge.translated()[MAIN]
        for number, (old, new) in enumerate(zip(NATIVE.split("\n"), translated.split("\n"))):
            if '"");' in old:
                self.assertIn('"");', new, "line %d" % number)

    def test_files_are_fit_for_cpp_editors(self):
        self.assertEqual(self.bridge.c_only(), set())


class LimitsSketchTest(NativeSketchTest):
    maxDiff = None
    sketch = LIMITS
    extra = {"/project/src/helpers.h": HELPERS, "/project/src/helper.c": HELPER}
    contains = "n=3, qt;"

    def test_line_numbers_stay(self):
        self.assertEqual(self.bridge.warnings, [])


class LifetimeTest(SketchTest):
    """Objects that pass through C functions are destroyed exactly once."""

    sketch = """
#include <Arduino.h>
#include <Gadget.h>
#include <cbridge.h>
static Tracker same(Tracker t) { return t; }
static Tracker make(int n) { Tracker t(n); if (n > 4) return t; return Tracker(n + 1); }
void setup(void) {
    for (int i = 3; i < 7; i++) {
        Tracker a = same(make(i)), b[2] = {make(1), Tracker(2)};
        Serial.print(same(a).number() + make(i).number());
        if (i == 5) continue;
        a = make(8);
        auto c = a;
        auto &d = b[1];
        d = c;
    }
}
void loop(void) {}
"""

    def test_sketch_runs(self):
        cxx = [compiler(["clang++", "g++", "c++"]), "-std=gnu++17", "-I", FAKE, "-I.",
               "-DFAKE_C_SETUP", "-fsanitize=address,undefined"]
        self.write(bridge_for(self.sketch, ARGS + ["-DFAKE_C_SETUP"]))
        self._cc("-fsanitize=address,undefined", "-c", "main.c", "-o", "main.o")
        self._run(*cxx, "main.o", "cbridge.cpp", os.path.join(FAKE, "fake.cpp"), "-o", "run")
        out = self._run(os.path.join(self.tmp, "run"))
        made = len(re.findall("new|copy", out))
        self.assertGreater(made, 20)
        self.assertEqual(made, out.count("end"), out)

    test_only_used_functions_are_defined = test_private_members_stay_hidden = None


class DotTest(unittest.TestCase):
    """What obj.method() and ptr->method() are translated to."""

    def check(self, code, expected, before=""):
        head = "#include <Arduino.h>\n#include <Gadget.h>\nCBRIDGE(Gadget, g);\n" + before
        text = head + "void setup(void) {\n%s\n}\n" % code
        bridge = bridge_for(text)
        bridge.generate()
        self.assertEqual(bridge.warnings, [])
        out = bridge.translated().get(MAIN, text)
        self.assertEqual(out.count("\n"), text.count("\n"))
        self.assertEqual(out[len(head):].split("{\n", 1)[1][:-3], expected)

    def test_pointer(self):
        self.check("Gadget *p = new Gadget; p->begin(); p -> play(true); delete p;",
                   "Gadget *p = Gadget_new(); Gadget_begin(p); Gadget_play(p, true); Gadget_delete(p);")

    def test_array_of_pointers(self):
        self.check("Gadget *a = 0, *b[2]; b[g.begin()]->play();",
                   "Gadget *a = 0, *b[2]; Gadget_play(b[g_begin()]);")

    def test_chain_through_a_class_the_code_never_names(self):
        self.check("int n = g.address().total();", "int n = Address_total(g_address());")

    def test_nested_calls_and_line_breaks(self):
        self.check("Serial.print(g\n  .self()\n  .begin());",
                   "Serial_print(Gadget_begin\n(g_self\n()));")

    def test_fields(self):
        self.check("g.last = g.last + 1; float f = g.reading.value;",
                   "g_set_last(g_last() + 1); float f = (*g_reading()).value;")

    def test_shadowing_variable_is_left_alone(self):
        self.check("struct other { int (*begin)(void); } *g; g->begin();",
                   "struct other { int (*begin)(void); } *g; g->begin();")
        self.check("other g; g.begin();", "other g; g.begin();",
                   "typedef struct { int (*begin)(void); } other;\n")

    def test_strings_comments_and_includes_are_left_alone(self):
        code = 'const char *s = "g.begin()"; /* g.begin() */ // g.begin()'
        self.check(code, code)

    def test_project_macros(self):
        self.check("MINE.begin(); START();", "g_begin(); START();",
                   "#define MINE g\n#define START() g.play()\n")

    def test_unsupported_things_are_reported_with_their_line(self):
        for code, message in (
                ("void setup(void) {\n Vec v;\n v = v + SerialUSB;\n}", "main.c:5: invalid operands"),
                ("void setup(void) {\n Gadget g;\n g.setCallback([g](int n) {});\n}",
                 "main.c:5: a lambda in C cannot capture 'g'")):
            bridge = bridge_for("#include <Arduino.h>\n#include <Gadget.h>\n" + code)
            bridge.generate()
            self.assertTrue(any(w.startswith(message) for w in bridge.warnings), bridge.warnings)

    def test_own_cpp_headers(self):
        header = "#pragma once\nclass Motor { public: void go(int n) {} private: int n; };\n"
        path = os.path.join(tempfile.mkdtemp(), "motor.h")
        self.addCleanup(shutil.rmtree, os.path.dirname(path), True)
        with open(path, "w") as f:
            f.write(header)
        bridge = bridge_for('#include <Arduino.h>\n#include "motor.h"\nMotor m;\n'
                            'void setup(void) { m.go(1); }\n', extra={path: header})
        _, cpp, _ = bridge.generate()
        self.assertIn("m.go(a0)", cpp)
        self.assertIn("m_go(1)", bridge.translated()[MAIN])
        self.assertIn("cbridge.h", bridge.translated()[path])

    def test_constants(self):
        self.check("switch (N) { case N: break; } int x[N] = {0};",
                   "switch (N) { case (3 + 1): break; } int x[(3 + 1)] = {0};",
                   "const int N = 3 + 1;\n")

    def test_unknown_method_warns(self):
        bridge = bridge_for("void setup(void) { Serial.prnt(1); }")
        bridge.generate()
        self.assertEqual(bridge.warnings, ["main.c:1: no member named 'prnt' in 'UARTLike'"])


class GeneratorTest(unittest.TestCase):
    def test_entry_stub_only_when_setup_has_cxx_linkage(self):
        text = "#include <Arduino.h>\nvoid setup(void) {}\nvoid loop(void) {}\n"
        self.assertIn('__asm__("setup")', bridge_for(text).generate()[1])
        self.assertNotIn("__asm__", bridge_for(text, ARGS + ["-DFAKE_C_SETUP"]).generate()[1])

    def test_no_entry_stub_when_setup_is_not_in_c(self):
        self.assertNotIn("__asm__", bridge_for("void helper(void) {}").generate()[1])

    def test_names_defined_by_the_project_are_left_alone(self):
        header, _, _ = bridge_for(
            "#include <Arduino.h>\nint tone(int a) { return a; }\n"
            "void Serial_begin(int x) {}\nvoid setup(void) { Serial_begin(tone(1)); }").generate()
        self.assertNotIn("cbridge_tone", header)
        self.assertNotIn("Serial_begin", header)

    def test_inactive_preprocessor_branches_are_ignored(self):
        text = ("#include <Arduino.h>\n#ifdef OTHER_BOARD\n#include <NotThere.h>\n"
                "CBRIDGE(Nope, x);\n#else\n#include <Gadget.h>\nCBRIDGE(Gadget, x);\n#endif\n"
                "void setup(void) { x_begin(); }\n")
        bridge = bridge_for(text)
        self.assertIn("x.begin()", bridge.generate()[1])
        with self.assertRaisesRegex(RuntimeError, "NotThere"):
            bridge_for(text, ARGS + ["-DOTHER_BOARD"])

    def test_unknown_method_warns(self):
        bridge = bridge_for("void setup(void) { Serial_prnt(1); }")
        bridge.generate()
        self.assertEqual(bridge.warnings, ["Serial_prnt: no such method in C++"])

    def test_missing_header_message(self):
        with self.assertRaisesRegex(RuntimeError, "Is its library installed"):
            bridge_for("#include <NotThere.h>\n")

    def test_static_variables_are_shared_with_cpp(self):
        bridge = bridge_for("#include <Gadget.h>\nstatic char keys[2];\nbyte pins[2];\n"
                            "CBRIDGE(Grid, grid, keys, pins, 2, 0);\n")
        self.assertIn("cbridge_s_keys", bridge.generate()[1])
        self.assertIn("cbridge_s_keys = &keys;", bridge.translated()[MAIN])

    def test_unknown_class_message(self):
        with self.assertRaisesRegex(RuntimeError, "unknown C\\+\\+ class 'Nope'"):
            bridge_for("CBRIDGE(Nope, x);", strict=False).generate()


if __name__ == "__main__":
    unittest.main()
