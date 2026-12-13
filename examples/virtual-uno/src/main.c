// RGB LED lesson for a virtual Arduino UNO. See "Virtual boards" in the README.
#include <Arduino.h>
#include <cbridge.h>

#define RED 6
#define GREEN 5
#define BLUE 3

// Fade one channel down while another fades up.
static void fade(int from, int to) {
    for (int i = 0; i <= 255; i++) {
        analogWrite(from, 255 - i);
        analogWrite(to, i);
        delay(4);
    }
}

void setup(void) {
    Serial.begin(115200);
    Serial.println("Hello from C");
    pinMode(RED, OUTPUT);
    pinMode(GREEN, OUTPUT);
    pinMode(BLUE, OUTPUT);
}

void loop(void) {
    Serial.println("red to green");
    fade(RED, GREEN);
    Serial.println("green to blue");
    fade(GREEN, BLUE);
    Serial.println("blue to red");
    fade(BLUE, RED);
}
