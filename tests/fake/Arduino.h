#ifndef FAKE_ARDUINO_H
#define FAKE_ARDUINO_H

/* Compiler-predefined types keep this fixture independent of system headers,
   which pip's libclang cannot locate on its own. Redefinitions are identical. */
typedef __SIZE_TYPE__ size_t;
typedef __UINT8_TYPE__ uint8_t;
typedef __UINT16_TYPE__ uint16_t;
typedef __UINT32_TYPE__ uint32_t;
typedef uint8_t byte;

#ifdef __cplusplus
extern "C" {
#endif
void pinMode(uint8_t pin, uint8_t mode);
void delay(unsigned long ms);
#ifdef FAKE_C_SETUP
void setup(void);
void loop(void);
#endif
#ifdef __cplusplus
}

#ifndef FAKE_C_SETUP
void setup(void);
void loop(void);
#endif

void tone(uint8_t pin, unsigned int freq, unsigned long duration = 0);
long random(long max);
long random(long min, long max);

class String {
public:
    String(const char *s = "");
    String(const String &s);
    explicit String(int n);
    explicit String(char c);
    explicit String(double n, unsigned char digits = 1);
    String &operator=(const String &s);
    const char *c_str() const { return text; }
    unsigned int length() const;
    bool equals(const String &s) const;
    bool concat(const String &s);
    bool operator==(const char *s) const { return equals(s); }
    bool operator!=(const char *s) const { return !equals(s); }
    bool operator==(const String &s) const { return equals(s); }
    bool operator!=(const String &s) const { return !equals(s); }
    String &operator+=(const char *s) { concat(s); return *this; }
    String &operator+=(const String &s) { concat(s); return *this; }
    char operator[](unsigned int i) const { return text[i]; }
    char &operator[](unsigned int i) { return text[i]; }
    String substring(unsigned int from, unsigned int to) const;
private:
    char text[64];
};

class StringSumHelper : public String {  // like the real one
public:
    StringSumHelper(const String &s) : String(s) {}
    StringSumHelper(const char *s) : String(s) {}
};
StringSumHelper &operator+(const StringSumHelper &a, const String &b);
StringSumHelper &operator+(const StringSumHelper &a, const char *b);
StringSumHelper &operator+(const StringSumHelper &a, char b);
StringSumHelper &operator+(const StringSumHelper &a, int b);

class Print {
public:
    size_t print(const char *s);
    size_t print(const String &s);
    size_t print(char v);
    size_t print(int v);
    size_t print(unsigned long v);
    size_t print(double v, int digits = 2);
    size_t println(const char *s);
    virtual size_t write(uint8_t b) = 0;
    size_t write(const uint8_t *data, size_t size);
    virtual ~Print() {}
};

namespace arduino { class Stream : public Print { public: String readString(); }; }

class UARTLike : public arduino::Stream {
public:
    void begin(unsigned long baud);
    size_t write(uint8_t b);
    using Print::write;
    int available();
    operator bool() { return true; }
private:
    void hidden();
};

extern UARTLike SerialUSB;
#define Serial SerialUSB
#endif

#endif
