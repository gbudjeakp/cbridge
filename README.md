# cbridge

**A PlatformIO library for writing Arduino programs in C that call the C++ Arduino APIs and libraries.**

Write the calls exactly as in the C++ tutorials, in a `.c` file. There are no wrappers to write and no
new function names to learn:

```c
#include <Arduino.h>
#include <DHT.h>
#include <RTClib.h>
#include <cbridge.h>          // the only addition

DHT dht(2, DHT11);
RTC_DS3231 rtc;

void setup(void) {
    Serial.begin(9600);
    while (!Serial);
    dht.begin();
    if (!rtc.begin()) Serial.println("no clock");
}

void loop(void) {
    DateTime now = rtc.now();
    Serial.print(now.hour());
    Serial.print(':');
    Serial.println(dht.readTemperature());
    delay(2000);
}
```

Your file is compiled by the C compiler. cbridge reads the real library headers with a C++ parser
(libclang), generates C functions for what you use, and translates the C++ syntax to calls of those
functions before compiling.

## Quick start

cbridge is installed like any other library. Your project, boards, libraries and `platformio.ini` stay
the way you set them up.

1. Add it to the environment in your `platformio.ini`:

   ```ini
   lib_deps = https://github.com/gbudjeakp/cbridge.git#v0.1.0
   ```

   If you already have `lib_deps`, add the URL as another line. PlatformIO downloads cbridge on the next
   build. `#v0.1.0` keeps you on that [release](https://github.com/gbudjeakp/cbridge/releases); change
   it to upgrade.

2. Write C, for example the program above as `src/main.c`, and include `cbridge.h`.

3. Build as usual: `pio run`, `pio run -t upload`.

Including `cbridge.h` in a C file is what turns cbridge on. Without it the library does nothing.
C and C++ files can be mixed in one project.

The first build downloads libclang once, into PlatformIO's cache folder. Python is only used on your
computer during the build (PlatformIO's build hooks are Python); the board gets C and C++.

## What works in a C file

| C++ syntax | Examples |
| --- | --- |
| objects | `Servo servo;` `LiquidCrystal lcd(7, 8, 9);` `Keypad pad = Keypad(...);` `Servo arms[3];` |
| methods, with overloads and default arguments | `lcd.begin(16, 2);` `Serial.print(3.14, 4);` `arms[i].attach(9);` |
| chains and public fields | `rtc.now().hour()` `mfrc522.uid.size` `sensor.value = 3;` |
| objects inside functions | `DateTime now = rtc.now();` copied, assigned and destroyed as in C++ |
| pointers | `Servo *s = new Servo();` `s->attach(9);` `delete s;` |
| references | `sensor.read(value);` where C++ takes `int &value` |
| passing objects, also as a base class | `DallasTemperature sensors(&oneWire);` |
| `String` | methods, `==`, `!=`, `+=`, and passing it to functions |
| testing an object | `while (!Serial);` `if (client)` |
| scopes | `CRGB::Red` `Class::method()` `ns::function(x)` |
| template methods, as a statement | `FastLED.addLeds<WS2812B, 6, GRB>(leds, 10);` |
| library constants, macros, enums, callbacks | `server.on("/", handleRoot);` |
| `const int N = 4;` as an array size or `case` | accepted, unlike in plain C |

### What does not

- Defining classes, lambdas, `auto`, `cout <<`, other overloaded operators (`String + String`, `a[i]` on
  an object) and function overloading. Put that code in a `.h` and `.cpp` file next to your C files.
  If the header declares a class, C files can include it and use the class like one from a library.
- `static` objects or arrays of objects inside a function. Declare them outside; cbridge tells you.
- Your own C functions taking or returning a `String` (or another class that owns memory) by value. Use
  a pointer: `void show(String *s)` and `s->length()`.
- Objects of a template class need a macro: `CBRIDGE(Ring<int, 4>, ring);`.
- Template calls can only use global variables and constants as arguments.
- The result of your own function is not followed: write `Servo *s = pick(); s->attach(9);`, not
  `pick()->attach(9)`.
- `Serial.print(x == 1 ? 'a' : 'b')` prints a number, because characters are `int` in C. A plain
  `Serial.print('a')` is fine.
- If your project sets `lib_ldf_mode = off`, PlatformIO only sees the libraries in `lib_deps`, in that
  order. List cbridge there, after the libraries you call.

Methods that could not be exposed are listed with the reason in `SKIPPED.txt`, next to the generated
files, and the build prints a warning if your code uses one.

### Plain C names

Every method is also a C function, for code that should not use C++ syntax: `dht.begin()` is
`dht_begin()`, `s->attach(9)` is `Servo_attach(s, 9)`, `new Servo()` is `Servo_new()`. These functions take
and return objects as pointers. `CBRIDGE_EXPR(type, name, (params), C++ expression);` makes a C function
from any C++ expression.

## Virtual boards

You can run your firmware without hardware. cbridge is not involved; both tools take what `pio run` built.
Neither supports the **UNO R4**, so test UNO R4 projects on the board, or build for an UNO R3 if the
sketch uses nothing specific to the R4. [examples/virtual-uno](examples/virtual-uno) is set up for both.

**simavr** is free, runs on your computer and shows the serial output of an UNO R3. It has no LEDs,
sensors or displays. After `pio run`:

```sh
pio pkg exec -p platformio/tool-simavr -- simavr -m atmega328p -f 16000000 .pio/build/uno/firmware.elf
```

Stop it with Ctrl+C. For a Mega use `-m atmega2560` and the folder of that environment.

**[Wokwi](https://docs.wokwi.com/vscode/platformio)** shows a circuit with LEDs, displays, sensors and
buttons, for the UNO R3, Mega, ESP32, Pico and some STM32 boards. Install its VS Code extension and get a
licence with `F1` > `Wokwi: Request a new License` (needs an account; see its
[plans](https://wokwi.com/pricing)). Put `wokwi.toml` (which firmware to run) and `diagram.json` (the circuit)
next to `platformio.ini`, build, then choose `F1` > `Wokwi: Start Simulator`.

## Editors

An editor that reads these files as C would underline `DHT dht(2, DHT11);`. cbridge avoids that by telling
editors to read C files that use the C++ syntax as C++. They then know the real classes, so completion
and "go to definition" work. The build still uses the C compiler.

- **VS Code**: if the project has a `.vscode` folder, the first build adds the files to
  `files.associations` in `.vscode/settings.json`. Entries you already have are never changed; set a file
  to `"c"` to switch this off for it.
- **clangd, CLion, Vim, Emacs and others**: run `pio run -t compiledb`. The resulting
  `compile_commands.json` marks the files as C++.

The editor may then complain about C that C++ does not allow, such as `int *p = malloc(4);` without a cast.

## How it works

1. PlatformIO runs the script that comes with the library (`build.extraScript` in `library.json`) while it
   resolves dependencies. The script collects the real compiler's flags: include paths, defines, target and
   type sizes. libclang has no support for Xtensa chips (ESP8266, ESP32), so those headers are parsed
   for a 32-bit target with the same type sizes.
2. cbridge scans your C files for the names they use and the objects they declare.
   Code in inactive `#if` branches is ignored, so one file can serve several boards.
3. libclang parses the C++ headers and cbridge generates its own sources in
   `.pio/build/<env>/cbridge/`: the C declarations (`cbridge.h`) and the C++ functions behind them
   (`cbridge.cpp`). Only functions you use are compiled. Plain structs are copied to C, and their size
   and field offsets are checked against the C++ ones.
4. C++-only headers get a stand-in when included from your C files, so `#include <DHT.h>` works.
5. Just before compiling, a translator turns `dht.begin()` into `dht_begin()`, and so on, in a copy of the
   C file. Your files are never changed and compiler errors point to your original lines. It is not a
   C++ compiler: it handles the syntax listed above and leaves everything else to the C compiler.

## Development

To try changes to cbridge in a project, point the project at your copy with
`lib_deps = symlink:///path/to/cbridge`. To run the tests:

```sh
pip install libclang
python3 -m unittest discover tests -v
```

`test_generator.py` builds programs for your computer against a small fake Arduino core and runs them.
`test_virtual_board.py` builds real firmware and runs it on a virtual UNO; it is skipped without PlatformIO.
Both compile one sketch as C through cbridge and as C++, and both versions must print the same.

## Status

cbridge is at an early stage. On real hardware, one sketch has been run so far, on an UNO R4 WiFi
(`Serial`, `ArduinoLEDMatrix`, `analogWrite`); only its serial output was checked. On a virtual
UNO R3, a test sketch prints the same output in C and C++; it covers `Serial`, `String`, `EEPROM`, `Servo`, `RTClib` dates, and own classes. For these boards,
complete firmware was built (generate, compile, link):

| Chip family | Board built |
| --- | --- |
| AVR | UNO R3, Mega 2560 |
| megaAVR | UNO WiFi Rev2 |
| Renesas RA | UNO R4 WiFi |
| ESP32, ESP32-C3 | esp32dev, esp32-c3-devkitm-1 |
| ESP8266 | nodemcuv2 |
| RP2040 | Raspberry Pi Pico |
| nRF52 | Nano 33 BLE |
| SAM / SAMD | Due, Zero |
| STM32 | Nucleo F401RE |
| Teensy | Teensy 4.0 |

Libraries used in those builds: Servo, LiquidCrystal, Stepper, SimpleDHT, DHT, IRremote, Keypad,
LedControl, MFRC522, RTClib, EEPROM, Adafruit SSD1306 / GFX / NeoPixel / BME280, OneWire,
DallasTemperature, MPU6050, FastLED, ArduinoLEDMatrix, and the ESP WiFi, WebServer, HTTPClient and
Preferences libraries. Not every board was built with every library.

## License

MIT, see [LICENSE](LICENSE).
