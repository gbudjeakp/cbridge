# cbridge

**cbridge is a PlatformIO library that lets you write Arduino sketches in C (main.c) while using C++ Arduino libraries with their normal syntax: `dht.begin()`, `String + String`, lambdas, classes. You only add `#include <cbridge.h>`.**

```c
#include <Arduino.h>
#include <DHT.h>
#include <cbridge.h>          // the only addition

DHT dht(2, DHT11);

void setup(void) {
    Serial.begin(9600);
    dht.begin();
}

void loop(void) {
    Serial.println("Temperature: " + String(dht.readTemperature()) + " C");
    delay(2000);
}
```

This is `src/main.c`, built by the C compiler. There are no wrappers to write and no new functions to learn.

## Use it

You need a [PlatformIO](https://platformio.org) project that uses the Arduino framework.

1. Add cbridge to `platformio.ini`, next to the other libraries you use:

   ```ini
   lib_deps = gbudjeakp/cbridge
   ```

2. Name your file `main.c` and add `#include <cbridge.h>`.
3. Build and upload as usual: `pio run -t upload`.

The first build downloads a C++ parser (libclang), once. C and C++ files can be mixed in one project.

In VS Code, the first build also sets your C files to be *shown* as C++, so the editor does not underline
`dht.begin()`. For other editors, run `pio run -t compiledb`.

## What you can write

Objects, methods, `String` with `+` and `[]`, references, `new`/`delete`, `auto`, lambdas, `for (x : array)`,
templates, default arguments, overloaded functions, and your own classes.

What does not work in a C file:

- **Lambdas cannot capture local variables.** Use a global variable.
- **No `std::vector` and other standard library objects.** Use them inside a class, or in a `.cpp` file.
- **`for (x : list)` only works with arrays.**

If cbridge cannot translate something, the build prints the file, the line and the reason.

## If the upload fails

`No device found` on an **UNO R4 WiFi** is a problem between the computer and the board, not your code.
Unplug the board, wait 10 seconds and plug it back in. If that does not help, press RESET twice quickly
and upload again. Debugging over USB causes this too: unplug the board afterwards.

## Work on cbridge

You need Python 3, PlatformIO, and a C and C++ compiler (clang or gcc).

```sh
git clone https://github.com/gbudjeakp/cbridge.git
cd cbridge
python3 -m venv .venv && . .venv/bin/activate
pip install libclang==18.1.1 platformio
```

To try your changes in a project, use your copy: `lib_deps = symlink:///path/to/cbridge`.

### Test

Every test builds the same sketch as C and as C++. Both must print the same.

| Where it runs | Command |
| --- | --- |
| your computer, with a fake Arduino core (seconds) | `python3 -m unittest tests.test_generator tests.test_syntax` |
| a virtual UNO R3, with [simavr](https://github.com/buserror/simavr) (free, installed for you) | `python3 -m unittest tests.test_virtual_board` |
| a real board on USB (replaces its sketch) | `python3 tests/real_board.py renesas-ra uno_r4_wifi` |

The real board test takes the PlatformIO platform and board, and a port if it finds the wrong one.

To *see* LEDs and displays without a board, open [examples/virtual-uno](examples/virtual-uno) in VS Code with the
[Wokwi extension](https://docs.wokwi.com/vscode/getting-started), build, and run `Wokwi: Start Simulator`.
Neither simulator has the UNO R4.

### Find your way around

| File | What it does |
| --- | --- |
| `pio_script.py` | runs inside the PlatformIO build and ties everything together |
| `cbridge_scan.py` | reads the names and headers your C files use |
| `cbridge_lower.py` | moves classes and lambdas out of the C code |
| `cbridge_cxx.py` | translates the rest, for example `dht.begin()` to `dht_begin()` |
| `cbridge_core.py` | reads the C++ headers and generates those functions |

Your files are never changed. To see what was generated, look in `.pio/build/<env>/cbridge/`: `src/` has
the translated C, `lib/` the generated functions.

## Status

Early. It builds for UNO R3, Mega, UNO WiFi Rev2, UNO R4 WiFi, ESP32, ESP32-C3, ESP8266, Raspberry Pi Pico,
Nano 33 BLE, Due, Zero, STM32 Nucleo and Teensy 4.0. Of those, only the UNO R4 WiFi has run a sketch on real
hardware. Please [report](https://github.com/gbudjeakp/cbridge/issues) sketches that do not build.

MIT, see [LICENSE](LICENSE).
