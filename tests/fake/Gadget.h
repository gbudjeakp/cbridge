// A C++-only library header using the features real Arduino libraries use.
#pragma once
#include <Arduino.h>

namespace std {
template <class T> class function;
template <class R, class... A> class function<R(A...)> {
public:
    function(R (*f)(A...)) : f(f) {}
    R operator()(A... a) const { return f(a...); }
private:
    R (*f)(A...);
};
}

#define GADGET_KIND 11
#define GADGET_FAST (GADGET_KIND + 1)
#define loadAll(frames) loadSequence(frames, sizeof(frames))

enum BitOrder { LSB = 0, MSB = 1 };
enum class Mode : uint8_t { Off = 3, On = 4 };
const uint8_t GADGET_ADDRESS = 0x20 + 7;
static const uint8_t GADGET_FONT[] = {5, 6, 7};

struct Reading {
    float value;
    union { uint16_t word; struct { uint8_t low, high; }; };
    unsigned flag : 3;
    BitOrder order;
};

class Address {  // has private state: opaque in C
public:
    Address(int a, int b) : sum(a + b) {}
    int total() const { return sum; }
private:
    int sum;
};

class Uri {
public:
    Uri(const char *s) : s(s) {}
    const char *path() const { return s; }
private:
    const char *s;
};

class Gadget {
public:
    void route(const Uri &u, void (*cb)(int)) { cb(u.path()[1]); }
    Gadget() {}
    Gadget(uint8_t pin, uint8_t kind) : pin(pin), kind(kind) {}
    int begin() { return pin * 100 + kind; }
    void play(bool loop = false) { last = loop ? 2 : 1; }
    void setCallback(void (*cb)(int)) { cb(5); }
    void onEvent(std::function<void(const Reading &)> f) { f(reading); }
    void order(BitOrder o) { last = 10 + o; }
    Mode mode() const { return Mode::On; }
    void loadSequence(const uint32_t frames[][4], uint32_t bytes) { last = frames[1][0] + bytes; }
    String label() const { return String("label"); }
    void setLabel(const String &s) { name = s; }
    bool read(Reading &out) { out = reading; return true; }
    void join(const Address &a, Print *out) { last = a.total(); out->print("joined;"); }
    Address address() const { return Address(40, 2); }
    Gadget &self() { return *this; }
    void twin(int a = 0) { last = 20 + a; }
    void twin(int a, bool b, int c = 0) { last = 30 + a; }
    void twin(bool b = false) { last = 40; }  // twin() is ambiguous, also in C++
    void mix(const char *a, int b) { last = 1; }
    void mix(const char *a, const char *b) { last = 2; }
    template <class T> int size() { return sizeof(T); }
    static int version() { return 9; }
    int last = 0;
    Reading reading = {1.5f, {0x0201}, 3, MSB};
    String name;
private:
    uint8_t pin = 0, kind = 0;
};

class Grid {  // takes arrays defined by the sketch, like Keypad
public:
    Grid(char *keys, byte *pins, int n, Print *out) : keys(keys), pins(pins), n(n) {}
    int check() { return keys[1] + pins[1] + n; }
private:
    char *keys; byte *pins; int n;
};

template <class T> class RingBase { public: T first() { return T(7); } };
template <class T, int N> class Ring : public RingBase<T> {
public:
    void push(T v) { data[count++ % N] = v; }
    T at(int i = 0) { return data[i]; }
    int capacity() const { return N; }
private:
    T data[N]; int count = 0;
};

class Tracker {  // reports every constructor and destructor
public:
    Tracker(int id = 0) : id(id) { log("new"); }
    Tracker(const Tracker &o) : id(o.id + 100) { log("copy"); }
    Tracker &operator=(const Tracker &o) { id = o.id; log("assign"); return *this; }
    ~Tracker() { log("end"); }
    int number() const { return id; }
    explicit operator bool() const { return id > 5; }
private:
    void log(const char *what) { Serial.print(what); Serial.print(id); }
    int id;
};

struct Guard {  // only public members, but still not a plain struct
    Guard(int n) : n(n) {}
    ~Guard() { Serial.print("guard"); Serial.print(n); }
    int n;
};

class Clock {
public:
    Address now() { return Address(hours++, 30); }
    void adjust(const Address &a) { hours = a.total(); }
    void measure(int &a, float &b) { a = 7; b = 2.5; }
    bool same(Address a, const Address &b) { return a.total() == b.total(); }
    template <class T, int N> int drive(T *data, int n) { return data[0] + N + n; }
    enum Zone { Utc = 5, Local = 6 };
    int zone(Zone z) { return z * 2; }
private:
    int hours = 1;
};

typedef Ring<int, 2> SmallRing;

class Vec {  // has operators
public:
    Vec(int x = 0, int y = 0) : a(x), b(y) {}
    int x() const { return a; }
    int y() const { return b; }
    Vec operator+(const Vec &o) const { return Vec(a + o.a, b + o.b); }
    Vec operator-(const Vec &o) const { return Vec(a - o.a, b - o.b); }
    Vec operator-() const { return Vec(-a, -b); }
    Vec operator*(int n) const { return Vec(a * n, b * n); }
    Vec &operator+=(const Vec &o) { a += o.a; b += o.b; return *this; }
    bool operator==(const Vec &o) const { return a == o.a && b == o.b; }
    int &operator[](int i) { return i ? b : a; }
private:
    int a, b;
};

struct OutStream {} static Out;  // like the Streaming library
template <class T> OutStream &operator<<(OutStream &o, T v) { Serial.print(v); return o; }

template <class A, class B> A scale(A a, B b) { return a * b; }

namespace tools {
inline int twice(int v) { return 2 * v; }
class Helper { public: int three() { return 3; } };
}
