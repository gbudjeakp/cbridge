// Host implementation of the fake core, so generated code can really run.
#include <stdio.h>
#include <string.h>
#include <Arduino.h>

UARTLike SerialUSB;
String::String(const char *s) { snprintf(text, sizeof(text), "%s", s); }
String::String(const String &s) { memcpy(text, s.text, sizeof(text)); }
String &String::operator=(const String &s) { memcpy(text, s.text, sizeof(text)); return *this; }
unsigned int String::length() const { return strlen(text); }
bool String::equals(const String &s) const { return !strcmp(text, s.text); }
bool String::concat(const String &s) { strncat(text, s.text, sizeof(text) - length() - 1); return true; }
size_t Print::print(const char *s) { return write((const uint8_t *)s, strlen(s)); }
size_t Print::print(const String &s) { return print(s.c_str()); }
size_t Print::print(char v) { return write((uint8_t)v); }
size_t Print::print(int v) { char b[32]; snprintf(b, 32, "i%d;", v); return print(b); }
size_t Print::print(unsigned long v) { char b[32]; snprintf(b, 32, "u%lu;", v); return print(b); }
size_t Print::print(double v, int d) { char b[32]; snprintf(b, 32, "d%.*f;", d, v); return print(b); }
size_t Print::println(const char *s) { return print(s) + print("\n"); }
size_t Print::write(const uint8_t *data, size_t n) { for (size_t i = 0; i < n; i++) write(data[i]); return n; }
String arduino::Stream::readString() { return String("typed;"); }
void UARTLike::begin(unsigned long baud) { print(baud); }
size_t UARTLike::write(uint8_t b) { putchar(b); return 1; }
int UARTLike::available() { return 1; }
void tone(uint8_t, unsigned int f, unsigned long d) { printf("tone%u/%lu;", f, d); }
long random(long max) { return max; }
long random(long min, long max) { return min + max; }
extern "C" void pinMode(uint8_t, uint8_t) {}
extern "C" void delay(unsigned long) {}
int main() { setup(); loop(); return 0; }
