#include <Arduino.h>
#include <Preferences.h>
#include <WiFi.h>
#include <cctype>
#include <cerrno>
#include <cstdlib>
#include <cstring>

#include "bench.h"
#include "board_config.h"
#include "transport.h"

#if __has_include("wifi_config.h")
#include "wifi_config.h"
#else
#include "wifi_config.example.h"
#endif

namespace {
Preferences preferences;
char line[160];
size_t used = 0;
bool overflow = false;
bool wifiWasConnected = false;
bool configured = false;

struct WifiSettings {
    char ssid[33];
    char password[65];
};

struct NumericCommand {
    const char *name;
    Bench::Setting setting;
    long min;
    long max;
};

constexpr NumericCommand numeric[] = {
    {"load", Bench::Setting::Load, -2000000, 2000000},
    {"di", Bench::Setting::Di, 0, 15},
    {"bms", Bench::Setting::Bms, 0, 7},
    {"freeze", Bench::Setting::Freeze, 0, 1},
    {"sign", Bench::Setting::Sign, 0, 1},
    {"nmag", Bench::Setting::Nmag, -10, 10},
    {"drop_ack", Bench::Setting::DropAck, 0, 3},
    {"offline", Bench::Setting::Offline, 1, 3},
    {"do3_bypass", Bench::Setting::Bypass, 0, 1},
    {"soc", Bench::Setting::Soc, 0, 100},
    {"capacity", Bench::Setting::Capacity, 10, 1000000},
    {"heat", Bench::Setting::Heat, -20, 60},
    {"humidity", Bench::Setting::Humidity, 0, 100},
    {"hvac_fault", Bench::Setting::HvacFault, 0, 1},
};

void help() {
    Serial.println("Commands: status | wifi <ssid> <password> | load <W> | di <mask> | bms <flags>");
    Serial.println("          freeze <0|1> | sign <0|1> | nmag <mult> | drop_ack <opcode|none>");
    Serial.println("          offline <unit|none> | do3_bypass <0|1> | soc <%> | capacity <Wh>");
    Serial.println("          heat <C> | humidity <%> | hvac_fault <0|1>   (M5 cooling/dehumidifier, RTU unit 3)");
    Serial.println("          selftest | help");
}

void printStatus() {
    const auto s = Bench::snapshot();
    const uint32_t elapsed = millis() - s.lastCommand;
    const uint32_t remaining = s.running && elapsed < Bench::L1Ms ? Bench::L1Ms - elapsed : 0;
    Serial.printf("STATUS ip=%s do3=%s bypass=%u pcs_status=%u g2=%ld g4=%ld p_ac=%ld l1_ms=%lu "
                  "p_grid=%ld sample_seq=%u di_flags=%u bms_flags=%u sign=%u freeze=%u "
                  "soc=%u.%u%% capacity_wh=%ld cab_temp=%d.%d hum=%d.%d cooling=%u dehum=%u hvac_fault=%u\n",
                  WiFi.localIP().toString().c_str(), s.do3 ? "HIGH" : "LOW", s.bypass,
                  s.running, static_cast<long>(s.power), static_cast<long>(s.power),
                  static_cast<long>(s.power), static_cast<unsigned long>(remaining),
                  static_cast<long>(s.grid), s.sequence, s.di, Bench::effectiveBms(s), s.sign, s.frozen,
                  Bench::socPermille(s) / 10, Bench::socPermille(s) % 10, static_cast<long>(s.capacityWh),
                  s.cabTempDeci / 10, abs(s.cabTempDeci % 10), s.humDeci / 10, s.humDeci % 10, s.cooling, s.dehum,
                  s.hvacFault);
}

void connectWifi(const WifiSettings &settings) {
    pollTcp(false);
    WiFi.disconnect(false, false);
    WiFi.begin(settings.ssid, settings.password);
    configured = true;
    wifiWasConnected = false;
    Serial.println("WiFi connecting...");
}

void wifiCommand(char *arguments) {
    const bool quoted = *arguments == '"';
    char *ssid = arguments + quoted;
    char *end = quoted ? strchr(ssid, '"') : strpbrk(ssid, " \t");
    if (!end) {
        Serial.println("ERR usage: wifi <ssid> <password>; quote SSID if it contains spaces");
        return;
    }
    char *password = end + 1;
    if (quoted && *password && !isspace(static_cast<unsigned char>(*password))) {
        Serial.println("ERR expected a space after quoted SSID");
        return;
    }
    *end = '\0';
    while (isspace(static_cast<unsigned char>(*password))) {
        ++password;
    }
    const size_t ssidSize = strlen(ssid);
    const size_t size = strlen(password);
    const bool hexKey = size == 64 && strspn(password, "0123456789abcdefABCDEF") == size;
    if (!ssidSize || ssidSize > 32 || (size && !hexKey && (size < 8 || size > 63))) {
        Serial.println("ERR WiFi credential lengths");
        return;
    }
    WifiSettings settings{};
    memcpy(settings.ssid, ssid, ssidSize);
    memcpy(settings.password, password, size);
    if (!preferences.begin("zoe-bench", false)) {
        Serial.println("ERR could not open WiFi settings");
        return;
    }
    const size_t written = preferences.putBytes("wifi", &settings, sizeof(settings));
    preferences.end();
    if (written != sizeof(settings)) {
        Serial.println("ERR could not save WiFi settings");
        return;
    }
    Serial.println("OK WiFi saved");
    connectWifi(settings);
}

void execute(char *command) {
    while (isspace(static_cast<unsigned char>(*command))) {
        ++command;
    }
    if (!*command) {
        return;
    }
    char *argument = strpbrk(command, " \t");
    if (argument) {
        *argument++ = '\0';
        while (isspace(static_cast<unsigned char>(*argument))) {
            ++argument;
        }
    } else {
        argument = command + strlen(command);
    }
    if (!strcmp(command, "status") && !*argument) {
        printStatus();
        return;
    }
    if (!strcmp(command, "help") && !*argument) {
        help();
        return;
    }
    if (!strcmp(command, "selftest") && !*argument) {
        if (!startLoopbackCheck()) {
            Serial.println("ERR TCP listener unavailable or selftest busy");
        }
        return;
    }
    if (!strcmp(command, "wifi")) {
        wifiCommand(argument);
        return;
    }
    for (const auto &entry : numeric) {
        if (strcmp(command, entry.name)) {
            continue;
        }
        long value;
        if (!strcmp(argument, "none") && (entry.setting == Bench::Setting::DropAck ||
                                          entry.setting == Bench::Setting::Offline)) {
            value = entry.setting == Bench::Setting::DropAck ? -1 : 0;
        } else {
            errno = 0;
            char *end;
            value = strtol(argument, &end, 10);
            if (errno || end == argument || *end || value < entry.min || value > entry.max) {
                Serial.println("ERR invalid argument");
                return;
            }
        }
        Bench::configure(entry.setting, value);
        Serial.printf("OK %s\n", entry.name);
        return;
    }
    Serial.println("ERR unknown command; enter help");
}

void pollSerial() {
    for (size_t budget = 0; budget < sizeof(line) && Serial.available() > 0; ++budget) {
        const char byte = static_cast<char>(Serial.read());
        if (byte == '\n' || byte == '\r') {
            if (overflow) {
                Serial.println("ERR CLI command too long");
            } else if (used) {
                line[used] = '\0';
                execute(line);
            }
            memset(line, 0, sizeof(line));
            used = 0;
            overflow = false;
        } else if (!overflow && used < sizeof(line) - 1) {
            line[used++] = byte;
        } else {
            overflow = true;
        }
    }
}
}

void setup() {
    const bool protection = Bench::begin();
    Serial.begin(115200);
    Serial.println("\nZOE EMS ESP32 Simulator v1");
    Serial.printf("DO3 GPIO%d LOW=STOP; LED GPIO%d; L1 %lu ms; protection=%s\n", Board::Do3, Board::Led,
                  static_cast<unsigned long>(Bench::L1Ms), protection ? "ready" : "ERROR");
    const bool rtuReady = startRtu();
    Serial.printf("UART2 %s 9600 8E1 unit=1 RX=%d TX=%d DE=%d\n", rtuReady ? "ready" : "ERROR",
                  Board::RtuRx, Board::RtuTx, Board::RtuDe);
    help();
    WiFi.persistent(false);
    WiFi.mode(WIFI_STA);
    WiFi.setSleep(false);
    WiFi.setAutoReconnect(true);
    WifiSettings settings{SIM_WIFI_SSID, SIM_WIFI_PASSWORD};
    if (preferences.begin("zoe-bench", false)) {
        WifiSettings saved{};
        if (preferences.getBytesLength("wifi") == sizeof(saved) &&
            preferences.getBytes("wifi", &saved, sizeof(saved)) == sizeof(saved) &&
            saved.ssid[0] && !saved.ssid[32] && !saved.password[64]) {
            settings = saved;
        }
        preferences.end();
    }
    if (*settings.ssid) {
        connectWifi(settings);
    } else {
        Serial.println("WiFi not configured; enter wifi <ssid> <password>");
    }
    printStatus();
}

void loop() {
    pollSerial();
    const bool connected = configured && WiFi.status() == WL_CONNECTED;
    if (connected != wifiWasConnected) {
        wifiWasConnected = connected;
        if (connected) {
            Serial.printf("WiFi ready ip=%s\n", WiFi.localIP().toString().c_str());
        } else {
            Serial.println("WiFi disconnected");
        }
    }
    pollTcp(connected);
    delay(1);
}
