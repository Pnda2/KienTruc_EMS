#include "bench.h"
#include "board_config.h"
#include <driver/gpio.h>

namespace Bench {
namespace {
portMUX_TYPE lock = portMUX_INITIALIZER_UNLOCKED;
constexpr int64_t MwsPerWh = 3600LL * 1000;
State state{false, false, false, 0, 0, 0, 80000, 0, 3, 80000, 0, false, true, 1, -1, 0,
            DefaultCapacityWh * MwsPerWh / 2, DefaultCapacityWh, 250, 650, false, false, false, 0, 65};

// First-order drift toward a target: cabinet heats with |P| (30 kW -> +15 °C), cooling removes 12 °C,
// humidity drifts to ambient, the dehumidifier pulls it to 45 %. Time constants ~30 s / ~60 s.
float cabTemp = 25.0f, humidity = 65.0f;  // float state; registers carry x10 integers

void hvacStep(uint32_t samples) {
    const float heat = 25.0f + abs(state.power) / 2000.0f + state.heatC - (state.cooling ? 12.0f : 0.0f);
    const float hum = state.dehum ? 45.0f : state.ambientHum;
    for (uint32_t i = 0; i < samples; ++i) {
        cabTemp += (heat - cabTemp) / 150.0f;   // ~30 s (5 samples per second)
        humidity += (hum - humidity) / 300.0f;  // ~60 s
    }
    state.cabTempDeci = static_cast<int16_t>(lroundf(cabTemp * 10));
    state.humDeci = static_cast<int16_t>(lroundf(humidity * 10));
}
bool safetyReady = false;
volatile bool falling = false;
uint32_t lastSample = 0;

void IRAM_ATTR onDo3Fall() {
    portENTER_CRITICAL_ISR(&lock);
    falling = true;
    portEXIT_CRITICAL_ISR(&lock);
}

void stop() {
    state.running = false;
    state.power = 0;
}

void protect(uint32_t now) {
    state.do3 = gpio_get_level(static_cast<gpio_num_t>(Board::Do3)) != 0;
    const bool fell = falling;
    falling = false;
    if (!safetyReady || (!state.bypass && (!state.do3 || fell)) ||
        (state.running && now - state.lastCommand >= L1Ms)) {
        stop();
    }
}

void safetyTask(void *) {
    for (;;) {
        portENTER_CRITICAL(&lock);
        const uint32_t now = millis();
        protect(now);
        const uint32_t samples = (now - lastSample) / SampleMs;
        if (samples) {
            lastSample += samples * SampleMs;
            // Integrate PCS power into stored energy: + discharge lowers SOC, - charge raises it.
            const int64_t full = static_cast<int64_t>(state.capacityWh) * MwsPerWh;
            state.energyMws -= static_cast<int64_t>(state.power) * samples * SampleMs;
            state.energyMws = state.energyMws < 0 ? 0 : state.energyMws > full ? full : state.energyMws;
            hvacStep(samples);
            if (!state.frozen) {
                state.sequence += samples;
                state.grid = state.load - state.power;
            }
        }
        gpio_set_level(static_cast<gpio_num_t>(Board::Led), state.running);
        portEXIT_CRITICAL(&lock);
        vTaskDelay(1);
    }
}
}

bool begin() {
    pinMode(Board::Do3, INPUT_PULLDOWN);
    pinMode(Board::Led, OUTPUT);
    digitalWrite(Board::Led, LOW);
    attachInterrupt(digitalPinToInterrupt(Board::Do3), onDo3Fall, FALLING);
    lastSample = millis();
    const bool ready = xTaskCreate(safetyTask, "do3-l1-meter", 3072, nullptr, 5, nullptr) == pdPASS;
    portENTER_CRITICAL(&lock);
    safetyReady = ready;
    portEXIT_CRITICAL(&lock);
    return ready;
}

uint16_t socPermille(const State &s) {
    return static_cast<uint16_t>(s.energyMws * 1000 / (static_cast<int64_t>(s.capacityWh) * MwsPerWh));
}

uint16_t effectiveBms(const State &s) {
    // An empty pack forbids discharge and a full pack forbids charge, as a real BMS would.
    const uint16_t soc = socPermille(s);
    return s.bms & ~(soc >= 1000 ? 1 : 0) & ~(soc == 0 ? 2 : 0);
}

State snapshot() {
    portENTER_CRITICAL(&lock);
    protect(millis());
    const State saved = state;
    portEXIT_CRITICAL(&lock);
    return saved;
}

Reply command(uint16_t sequence, uint16_t opcode, int32_t power) {
    // At 400 V, the signed current register constrains representable power.
    constexpr int32_t MaxW = 32767 * 40;
    if (opcode > 3 || (opcode != 2 && power != 0) || power < -MaxW || power > MaxW) {
        return Reply::Rejected;
    }
    portENTER_CRITICAL(&lock);
    const uint32_t now = millis();
    protect(now);
    const bool permit = safetyReady && (state.do3 || state.bypass);
    bool accepted = false;
    switch (opcode) {
    case 0:
        stop();
        accepted = true;
        break;
    case 1:
        if (permit && state.di == 0 && !(effectiveBms(state) & 4)) {
            state.running = true;
            state.power = 0;
            accepted = true;
        }
        break;
    case 2:
        if (permit && state.running) {
            state.power = power;
            accepted = true;
        }
        break;
    case 3:
        accepted = permit && state.running;
        break;
    }
    Reply reply = Reply::Rejected;
    if (accepted) {
        if (opcode != 0) {
            state.lastCommand = now;
        }
        state.echo = sequence;
        reply = Reply::Ok;
        if (state.dropAck == opcode) {
            state.dropAck = -1;
            reply = Reply::Drop;
        }
    }
    gpio_set_level(static_cast<gpio_num_t>(Board::Led), state.running);
    portEXIT_CRITICAL(&lock);
    return reply;
}

void configure(Setting setting, int32_t value) {
    portENTER_CRITICAL(&lock);
    switch (setting) {
    case Setting::Load: state.load = value; break;
    case Setting::Di: state.di = value; break;
    case Setting::Bms: state.bms = value; break;
    case Setting::Freeze: state.frozen = value; break;
    case Setting::Sign: state.sign = value; break;
    case Setting::Nmag: state.pdcMultiplier = value; break;
    case Setting::DropAck: state.dropAck = value; break;
    case Setting::Offline: state.offline = value; break;
    case Setting::Soc:
        state.energyMws = static_cast<int64_t>(state.capacityWh) * MwsPerWh * value / 100;
        break;
    case Setting::Capacity: {
        const uint16_t soc = socPermille(state);
        state.capacityWh = value;
        state.energyMws = static_cast<int64_t>(value) * MwsPerWh * soc / 1000;
        break;
    }
    case Setting::Heat: state.heatC = value; break;
    case Setting::Humidity: state.ambientHum = value; break;
    case Setting::HvacFault:
        state.hvacFault = value;
        if (value) {
            state.cooling = state.dehum = false;
        }
        break;
    case Setting::Bypass:
        if (state.bypass != static_cast<bool>(value)) {
            stop();
            state.bypass = value;
        }
        break;
    }
    protect(millis());
    portEXIT_CRITICAL(&lock);
}

bool hvacCommand(uint16_t bits) {
    portENTER_CRITICAL(&lock);
    const bool ok = !state.hvacFault && bits <= 3;
    if (ok) {
        state.cooling = bits & 1;
        state.dehum = bits & 2;
    }
    portEXIT_CRITICAL(&lock);
    return ok;
}
}
