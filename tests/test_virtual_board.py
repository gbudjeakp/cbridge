"""Runs real firmware on a virtual Arduino UNO (simavr) and compares C with C++.

The same sketch is built as main.c through cbridge and as main.cpp without it. Needs
PlatformIO; the first run downloads the AVR toolchain, simavr and RTClib.
"""

import os
import re
import shutil
import subprocess
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PIO = shutil.which("pio") or shutil.which("platformio")

INI = """
[env:uno]
platform = atmelavr
board = uno
framework = arduino
lib_deps =
    adafruit/RTClib
    arduino-libraries/Servo
platform_packages = platformio/tool-simavr
"""

COUNTER = """#pragma once
#include <Arduino.h>
class Counter {  // reports its own copies and destruction
public:
    Counter(int n = 0) : n(n) { say("new "); }
    Counter(const Counter &o) : n(o.n + 100) { say("copy "); }
    ~Counter() { say("end "); }
    Counter &add(int by = 1) { n += by; return *this; }
    void split(int &tens, int &ones) const { tens = n / 10; ones = n % 10; }
    int n;
private:
    void say(const char *what) { Serial.print(what); Serial.println(n); }
};
"""

RELAY = """#pragma once
class Relay { public: Relay(int pin); bool toggle(); private: int pin; bool on = false; };
"""
RELAY_CPP = """#include <Arduino.h>
#include "relay.h"
Relay::Relay(int pin) : pin(pin) {}
bool Relay::toggle() { on = !on; pinMode(pin, OUTPUT); digitalWrite(pin, on); return digitalRead(pin); }
"""

SKETCH = r"""
#include <Arduino.h>
#include <avr/sleep.h>
#include <EEPROM.h>
#include <RTClib.h>
#include <Servo.h>
#include <Counter.h>
#include <cbridge.h>
#include "relay.h"

Relay relay(7);
const byte SIZE = 3;
int values[SIZE] = {3, 1, 2};
Counter total(40);
Servo servos[2];

void numbers(void) {
    Serial.println(42, HEX);
    Serial.println(3.14159, 4);
    Serial.println(-7L);
    Serial.println('c');
    Serial.println(F("from flash"));
    for (int i = 0; i < SIZE; i++) { Serial.print(values[i]); Serial.print(','); }
    Serial.println();
}

void objects(void) {
    int tens, ones;
    total.add().add(5);
    total.split(tens, ones);
    Serial.println(tens);
    Serial.println(ones);
    Serial.println(total.add(2).n);
    Counter one(1);
    Counter two = one;
    two.n = 7;
    for (int i = 0; i < 2; i++) { Counter inner(i + 10); if (i == 0) continue; inner.add(); }
    Counter *made = new Counter(50);
    made->add(3);
    delete made;
}

void strings(void) {
    String s = "cbridge";
    s += " on AVR ";
    s += String(328);
    Serial.println(s);
    Serial.println(s.length());
    if (s.startsWith("cb") && s != "x") Serial.println(s.substring(3, 7));
    String copy = s;
    copy.toUpperCase();
    Serial.println(copy);
    if (copy == s) Serial.println("wrong");
}

void dates(void) {
    DateTime start(2024, 2, 28, 23, 59, 50);
    DateTime later = DateTime(start.unixtime() + 86400L + 15);
    Serial.print(later.year()); Serial.print('-');
    Serial.print(later.month()); Serial.print('-');
    Serial.print(later.day()); Serial.print(' ');
    Serial.println(later.hour());
    start = later;
    Serial.println(start.dayOfTheWeek());
}

void hardware(void) {
    pinMode(13, OUTPUT);
    digitalWrite(13, HIGH);
    Serial.println(digitalRead(13));
    Serial.println(relay.toggle());
    Serial.println(relay.toggle());
    EEPROM.write(5, 123);
    Serial.println(EEPROM.read(5));
    servos[1].attach(9);
    servos[1].write(90);
    Serial.println(servos[1].read());
    Serial.println(servos[0].attached());
    unsigned long before = millis();
    delay(20);
    Serial.println(millis() - before >= 15);
}

void setup(void) {
    Serial.begin(115200);
    while (!Serial);
    numbers();
    objects();
    strings();
    dates();
    hardware();
    for (int i = 0; i < 200; i++) { String again = "leak?"; again += i; DateTime t(2024, 1, 1); }
    String alive = "memory ok";
    Serial.println(alive);
    Serial.println("done");
    Serial.flush();
    noInterrupts();  // simavr stops when the CPU sleeps forever
    sleep_mode();
}

void loop(void) {}
"""


@unittest.skipUnless(PIO, "PlatformIO is not installed")
class VirtualBoardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def run_sketch(self, name, text, ini=INI):
        project = os.path.join(self.tmp, name.replace(".", "_"))
        for path, content in (("platformio.ini", ini), ("src/" + name, text),
                              ("lib/Counter/Counter.h", COUNTER), ("src/relay.h", RELAY),
                              ("src/relay.cpp", RELAY_CPP)):
            path = os.path.join(project, path)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(content)
        build = subprocess.run([PIO, "run", "-d", project], capture_output=True, text=True)
        self.assertEqual(build.returncode, 0, build.stdout[-3000:] + build.stderr[-3000:])
        board = subprocess.run(
            [PIO, "pkg", "exec", "-p", "platformio/tool-simavr", "--", "simavr",
             "-m", "atmega328p", "-f", "16000000", ".pio/build/uno/firmware.elf"],
            capture_output=True, text=True, timeout=60, cwd=project)
        # simavr colours the serial output and shows line ends as dots
        return [line[:-2] for line in re.findall(r"\x1b\[32m(.*?)\x1b\[0m", board.stdout)]

    def test_c_behaves_like_cpp(self):
        expected = self.run_sketch("main.cpp", SKETCH.replace("#include <cbridge.h>\n", ""))
        self.assertEqual(expected[-2:], ["memory ok", "done"])
        actual = self.run_sketch(
            "main.c", SKETCH, INI.replace("lib_deps =", "lib_deps =\n    symlink://" + REPO))
        self.assertEqual(actual, expected)


if __name__ == "__main__":
    unittest.main()
