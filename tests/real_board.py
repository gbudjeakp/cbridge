"""Runs a sketch on a connected board, as C through cbridge and as C++, and compares.

    python3 tests/real_board.py renesas-ra uno_r4_wifi        platform and board
    python3 tests/real_board.py atmelavr uno /dev/ttyUSB0     with a port

This replaces the sketch on the board. Only the serial port and the LED on the board are
used, so it does not matter what is connected to the pins.
"""

import difflib
import json
import os
import subprocess
import sys
import tempfile

from test_virtual_board import COMMON, PIO, REPO, write_project

INI = """
[env:board]
platform = %s
board = %s
framework = arduino
lib_deps =
    symlink://%s
    adafruit/RTClib
%s"""
MAIN = """
void setup(void) { Serial.begin(115200); }
void loop(void) { if (Serial.read() == 'g') run(); }
"""
# Runs in PlatformIO's Python, which has pyserial. The sketch starts when it gets a 'g'.
READ = """
import sys, time, serial
from platformio.device.finder import SerialPortFinder
port = sys.argv[1] or SerialPortFinder().find()
time.sleep(3)
with serial.Serial(port, 115200, timeout=1) as s:
    time.sleep(2)
    s.reset_input_buffer()
    s.write(b"g")
    out, end = b"", time.time() + 30
    while time.time() < end and not out.endswith(b"done\\r\\n"):
        out += s.read(s.in_waiting or 1)
sys.stdout.write(out.decode("utf-8", "replace").replace("\\r", ""))
"""


def main():
    if len(sys.argv) not in (3, 4):
        sys.exit(__doc__)
    port = sys.argv[3] if len(sys.argv) > 3 else ""
    info = subprocess.run([PIO, "system", "info", "--json-output"], capture_output=True, text=True)
    python = json.loads(info.stdout)["python_exe"]["value"]
    outputs = []
    for name in ("main.cpp", "main.c"):
        with tempfile.TemporaryDirectory() as project:
            text = COMMON + MAIN
            if name == "main.cpp":
                text = text.replace("#include <cbridge.h>\n", "")
            write_project(project, name, text, INI % (
                sys.argv[1], sys.argv[2], REPO, "upload_port = %s\n" % port if port else ""))
            os.remove(os.path.join(project, "src", "relay.cpp"))
            print("uploading %s..." % name, flush=True)
            build = subprocess.run([PIO, "run", "-d", project, "-t", "upload"],
                                   capture_output=True, text=True)
            if build.returncode:
                sys.exit((build.stdout + build.stderr)[-800:])
            result = subprocess.run([python, "-c", READ, port], capture_output=True, text=True)
            if result.returncode or not result.stdout.endswith("done\n"):
                sys.exit("no complete output from the board:\n" + result.stdout + result.stderr)
            outputs.append(result.stdout.splitlines())
    if outputs[0] != outputs[1]:
        print("\n".join(difflib.unified_diff(*outputs, "C++", "C", lineterm="")))
        sys.exit("DIFFERENT")
    print("\n".join(outputs[1]))
    print("OK: C and C++ print the same %d lines" % len(outputs[1]))


if __name__ == "__main__":
    main()
