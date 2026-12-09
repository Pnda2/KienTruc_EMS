#pragma once

#include <Arduino.h>

namespace Bench {
constexpr uint32_t L1Ms = 1200;
constexpr uint32_t SampleMs = 200;
constexpr int32_t DefaultCapacityWh = 2000;

struct State {
    bool do3;
    bool bypass;
    bool running;
    int32_t power;
    uint16_t echo;
    uint32_t lastCommand;
    int32_t load;
    uint16_t di;
    uint16_t bms;
    int32_t grid;
    uint16_t sequence;
    bool frozen;
    bool sign;
    int32_t pdcMultiplier;
    int8_t dropAck;
    uint8_t offline;
    int64_t energyMws;   // stored energy, milliwatt-seconds
    int32_t capacityWh;
    // M5: cabinet cooling + dehumidifier on RS485 (RTU unit 3)
    int16_t cabTempDeci;  // °C x10
    int16_t humDeci;      // %RH x10
    bool cooling;
    bool dehum;
    bool hvacFault;
    int16_t heatC;        // extra ambient heat for tests, °C
    int16_t ambientHum;   // ambient humidity, %
};

enum class Reply { Ok, Rejected, Drop };
enum class Setting { Load, Di, Bms, Freeze, Sign, Nmag, DropAck, Offline, Bypass, Soc, Capacity, Heat, Humidity, HvacFault };

bool begin();
State snapshot();
uint16_t socPermille(const State &s);
uint16_t effectiveBms(const State &s);
Reply command(uint16_t sequence, uint16_t opcode, int32_t power);
void configure(Setting setting, int32_t value);
bool hvacCommand(uint16_t bits);  // bit0 cooling, bit1 dehumidifier; false while faulted
}
