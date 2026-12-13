"""Small pieces of C++ syntax. Each is built as C through cbridge and as C++, and both
programs must print the same."""

import os
import subprocess
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_generator import ARGS, FAKE, MAIN, bridge_for, compiler  # noqa: E402

HEAD = """#include <Arduino.h>
#include <Gadget.h>
#include <cbridge.h>
Gadget sensor(1, 2);
Clock rtc;
"""
# name: (code at file scope, code in setup)
CASES = {
    "struct with String": (
        'struct Item { String name; int n; };\n'
        'Item items[2] = {{"a", 1}, {"b", 2}};\n'
        'Item one;',
        'one.name = "x"; one.n = 4; Serial.print(one.name); '
        'Serial.print(items[1].name + items[0].n); items[1].n++; '
        'Serial.print(items[1].n);'),
    "struct with method": (
        'struct P { int x, y; int sum() { return x + y; } };',
        'P p = {1, 2}; Serial.print(p.sum()); p.x = 5; '
        'Serial.print(p.sum()); P *q = &p; Serial.print(q->sum());'),
    "inherit": (
        'class Loud : public Gadget { public: Loud() : Gadget(3, 4) {} '
        'int twice() { return begin() * 2; } };\n'
        'Loud loud;',
        'Serial.print(loud.twice()); Serial.print(loud.begin()); '
        'loud.play(); Serial.print(loud.last);'),
    "enum class": (
        'enum class State { Idle, Run = 4 };\n'
        'State state = State::Idle;',
        'if (state == State::Idle) state = State::Run; '
        'Serial.print((int)state); '
        'switch (state) { case State::Run: Serial.print("run"); break; '
        'default: break; }'),
    "while string": (
        "",
        'String s = "a"; while (s.length() < 4) s += "b"; '
        'Serial.print(s); for (int i = 0; i < 2; i++) s = s + i; '
        'Serial.print(s); do { s = s + "!"; } '
        'while (s.length() < 9 && s != "x"); Serial.print(s);'),
    "ternary strings": (
        "",
        'int n = 2; String a = "a", b = "b"; String c = n > 1 ? a : b; '
        'Serial.print(c); Serial.print(n > 5 ? a : b); '
        'Serial.print(n ? a + b : b + a);'),
    "conditional own": (
        'String mk(int n) { return String(n); }',
        'int n = 2; Serial.print(n > 1 ? mk(1) + "a" : String("b")); '
        'if (n > 1 && mk(2) + "x" == "2x") Serial.print("ok");'),
    "if else chain": (
        "",
        'String cmd = "on"; if (cmd == "off") Serial.print(0); '
        'else if (cmd + "!" == "on!") Serial.print(1); '
        'else Serial.print(2);'),
    "switch": (
        "",
        'int n = 2; '
        'switch (n) { case 1: Serial.print(String(n) + "a"); break; '
        'case 2: Serial.print(String(n) + "b"); break; }'),
    "pointer deref": (
        'static void f(String *s) { *s += "x"; *s = *s + "y"; '
        'Serial.print((*s).length() == 3); Serial.print(*s); }',
        'String s = "a"; f(&s); String t = *(&s); Serial.print(t);'),
    "array param": (
        'static int total(int values[], int n) { String s; '
        'int sum = 0; for (int i = 0; i < n; i++) { s = s + values[i]; '
        'sum += values[i]; } Serial.print(s); return sum; }\n'
        'static void names(String list[], int n) { for (int i = 0; '
        'i < n; i++) Serial.print(list[i] + ","); }',
        'int v[3] = {1, 2, 3}; Serial.print(total(v, 3)); '
        'String l[2] = {"p", "q"}; names(l, 2);'),
    "class uses C fn": (
        'static int helper(int a) { return a + 1; }\n'
        'static const int LIMIT = 9;\n'
        'int counter = 3;\n'
        'class U { public: int go() { counter++; '
        'return helper(counter) + LIMIT; } };\n'
        'U u;',
        'Serial.print(u.go()); Serial.print(counter);'),
    "class uses fn w/ string": (
        'String tag(const String &s) { return "<" + s + ">"; }\n'
        'class V { public: void go() { Serial.print(tag("q")); } };\n'
        'V v;',
        'v.go();'),
    "template own": (
        'template <class T> T biggest(T a, '
        'T b) { return a > b ? a : b; }',
        'Serial.print(biggest(2, 3)); Serial.print(biggest(2.5, 1.5));'),
    "function pointer": (
        'static void hit(int n) { Serial.print(n); }\n'
        'void (*table[2])(int) = {hit, hit};',
        'table[1](4); sensor.setCallback(table[0]); '
        'sensor.setCallback(&hit);'),
    "const object param": (
        'static int f(const Address &a, '
        'Address b) { return a.total() - b.total(); }',
        'Address x(5, 5); Serial.print(f(x, Address(1, 1))); '
        'Serial.print(f(rtc.now(), rtc.now()));'),
    "chained ops": (
        "",
        'Vec a(1, 2); a += Vec(1, 1); a = a + a * 2 - Vec(0, 1); '
        'Serial.print(a.x()); Serial.print(a[1]); a[1] = 7; a[0]++; '
        'Serial.print(a[0] * a[1]); if (!(a == Vec(0, '
        '0))) Serial.print("ne");'),
    "compound lit/macros": (
        '#define LOG(x) Serial.print(x)\n'
        '#define NAME "dev"\n'
        '#define BOTH(a, b) (String(a) + b)',
        'LOG("z"); LOG(String(NAME) + "1"); LOG(NAME + String(2)); '
        'Serial.print(BOTH(1, "k"));'),
    "shadow": (
        'int s = 5;',
        'Serial.print(s); { String s = "in"; Serial.print(s + "ner"); '
        '} Serial.print(s + 1);'),
    "static in loop": (
        'static void tick() { static int n = 0; static String h = "h"; '
        'n++; h += String(n); Serial.print(h); }',
        'tick(); tick();'),
    "new array / nullptr": (
        "",
        'Gadget *g = nullptr; if (g == nullptr) g = new Gadget(1, 1); '
        'if (g) Serial.print(g->begin()); delete g; '
        'int *a = new int[3]; a[1] = 4; Serial.print(a[1]); delete[] a;'),
    "brace init": (
        'Vec start{3, 4};',
        'Vec v{1, 2}; Vec w = {5, 6}; '
        'Serial.print(v.x() + w.y() + start.x()); int n{3}; '
        'Serial.print(n);'),
    "namespace": (
        'namespace cfg { const int pin = 4; '
        'int twice(int n) { return n * 2; } }',
        'Serial.print(cfg::pin); Serial.print(cfg::twice(5));'),
    "auto refs fn": (
        'static Gadget &g() { return sensor; }',
        'auto &x = g(); x.play(); Serial.print(x.last); '
        'const auto y = rtc.now(); Serial.print(y.total()); '
        'auto b = true; Serial.print(b);'),
    "lambda capture global": (
        'int hits = 0;',
        'sensor.setCallback([](int n) { hits += n; }); '
        'Serial.print(hits); auto sq = [](int v) { return v * v; }; '
        'Serial.print(sq(4));'),
    "default+overload": (
        'static void out(int a, int b = 2) { Serial.print(a + b); }\n'
        'static void out(const char *s, '
        'bool nl = false) { Serial.print(s); '
        'if (nl) Serial.print("nl"); }\n'
        'static void out(char c) { Serial.print(c); }',
        'out(1); out(1, 5); out("t"); out("t", true); out(\'c\');'),
    "array of struct plain": (
        'typedef struct { int pin; const char *name; } Led;\n'
        'Led ledList[] = {{1, "r"}, {2, "g"}};',
        'for (const Led &l : ledList) { Serial.print(l.name + String(l.pin)); '
        '} Led first = ledList[0]; '
        'Serial.print(String(first.name) + first.pin);'),
    "return string literal": (
        'static String st(int c) { switch (c) { case 1: return "one"; '
        'default: return String(c) + "?"; } }',
        'Serial.print(st(1) + st(2)); '
        'if (st(1) == "one") Serial.print("y");'),
    "comments": (
        "",
        'Serial.print(String(1) + // don\'t\n'
        ' "b" /* it\'s */ + 2);'),
}


class SyntaxTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.cxx = [compiler(["clang++", "g++", "c++"]), "-std=gnu++17", "-w", "-DFAKE_C_SETUP",
                    "-I", FAKE]

    def write(self, name, text):
        path = os.path.join(self.tmp, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def run_in(self, *command):
        result = subprocess.run(command, capture_output=True, text=True, cwd=self.tmp)
        self.assertEqual(result.returncode, 0, result.stderr[:3000])
        return result.stdout

    def compare(self, top, body):
        text = HEAD + top + "\nvoid setup(void) {\n" + body + "\n}\nvoid loop(void) {}\n"
        fake = os.path.join(FAKE, "fake.cpp")
        self.write("plain/cbridge.h", "")
        self.write("plain.cpp", text)
        self.run_in(*self.cxx, "-Iplain", "plain.cpp", fake, "-o", "as_cpp")
        bridge = bridge_for(text, ARGS + ["-DFAKE_C_SETUP"])
        header, cpp, _ = bridge.generate()
        self.assertEqual(bridge.warnings, [])
        self.write("cbridge.h", header)
        self.write("cbridge.cpp", cpp)
        self.write("main.c", bridge.translated().get(MAIN, text))
        self.write("shims/Gadget.h", '#include "cbridge.h"\n')
        self.run_in(compiler(["clang", "gcc", "cc"]), "-std=gnu11", "-w", "-Ishims", "-I.", "-I",
                    FAKE, "-c", "main.c", "-o", "main.o")
        self.run_in(*self.cxx, "-I.", "main.o", "cbridge.cpp", fake, "-o", "as_c")
        self.assertEqual(self.run_in("./as_c"), self.run_in("./as_cpp"))

    def test_same_output(self):
        for name, (top, body) in CASES.items():
            with self.subTest(name):
                self.compare(top, body)


if __name__ == "__main__":
    unittest.main()
