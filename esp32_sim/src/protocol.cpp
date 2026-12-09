#include "protocol.h"
#include "bench.h"
#include <cstring>

uint16_t readWord(const uint8_t *bytes) {
    return (static_cast<uint16_t>(bytes[0]) << 8) | bytes[1];
}

void writeWord(uint8_t *bytes, uint16_t value) {
    bytes[0] = value >> 8;
    bytes[1] = value & 0xff;
}

uint16_t modbusCrc(const uint8_t *bytes, size_t length) {
    uint16_t crc = 0xffff;
    for (size_t i = 0; i < length; ++i) {
        crc ^= bytes[i];
        for (unsigned bit = 0; bit < 8; ++bit) {
            crc = (crc >> 1) ^ ((crc & 1) ? 0xa001 : 0);
        }
    }
    return crc;
}

namespace {
size_t exception(uint8_t fc, uint8_t code, uint8_t *reply) {
    reply[0] = fc | 0x80;
    reply[1] = code;
    return 2;
}

template<size_t N>
size_t registers(const uint16_t (&words)[N], uint8_t *reply) {
    reply[0] = 3;
    reply[1] = N * 2;
    for (size_t i = 0; i < N; ++i) {
        writeWord(reply + 2 + 2 * i, words[i]);
    }
    return N * 2 + 2;
}

uint16_t hi(int32_t value) { return static_cast<uint32_t>(value) >> 16; }
uint16_t lo(int32_t value) { return static_cast<uint32_t>(value) & 0xffff; }

int32_t readSigned(const uint8_t *bytes) {
    const uint32_t raw = (static_cast<uint32_t>(readWord(bytes)) << 16) | readWord(bytes + 2);
    return raw <= INT32_MAX ? static_cast<int32_t>(raw) : static_cast<int64_t>(raw) - (1LL << 32);
}

size_t readDevice(uint8_t unit, const uint8_t *req, size_t length, const Bench::State &s, uint8_t *reply) {
    if (length != 5) {
        return exception(3, 3, reply);
    }
    const uint16_t count = readWord(req + 3);
    if (readWord(req + 1) || count != (unit == 1 ? 12 : unit == 2 ? 10 : 1)) {
        return exception(3, 2, reply);
    }
    switch (unit) {
    case 1: {
        const int32_t pdc = s.power * s.pdcMultiplier;
        // Keep I based on the nominal model when deliberately injecting N-mag.
        const int32_t current = (s.power + (s.power >= 0 ? 20 : -20)) / 40;
        const uint16_t words[] = {static_cast<uint16_t>(s.running), hi(s.power), lo(s.power),
            hi(s.power), lo(s.power), hi(s.power), lo(s.power), hi(pdc), lo(pdc),
            4000, static_cast<uint16_t>(current), s.echo};
        return registers(words, reply);
    }
    case 2: {
        // Cell voltage follows SOC linearly so the reading stays plausible: 3.0-3.4 V min cell.
        const uint16_t soc = Bench::socPermille(s);
        const uint16_t minCell = 3000 + soc * 2 / 5;
        // Limits taper like a real BMS: charge 30 kW up to 85 %, 0 W at 100 %; discharge 30 kW down to 20 %, 0 W at 5 %.
        const int32_t charge = soc <= 850 ? 30000 : 30000 * (1000 - soc) / 150;
        const int32_t discharge = soc >= 200 ? 30000 : (soc <= 50 ? 0 : 30000 * (soc - 50) / 150);
        const uint16_t words[] = {Bench::effectiveBms(s), soc, minCell, static_cast<uint16_t>(minCell + 200),
            250, hi(charge), lo(charge), hi(discharge), lo(discharge), 230};
        return registers(words, reply);
    }
    default: {
        const uint16_t words[] = {s.di};
        return registers(words, reply);
    }
    }
}
}

size_t tcpPdu(uint8_t unit, const uint8_t *req, size_t length, uint8_t *reply) {
    const auto s = Bench::snapshot();
    if (!length || s.offline == unit) {
        return 0;
    }
    const uint8_t fc = req[0];
    if (unit < 1 || unit > 3) {
        return exception(fc, 0x0b, reply);
    }
    if (fc == 3) {
        return readDevice(unit, req, length, s, reply);
    }
    if (fc != 16 || unit != 1) {
        return exception(fc, 1, reply);
    }
    if (length != 14 || req[5] != 8) {
        return exception(fc, 3, reply);
    }
    if (readWord(req + 1) != 32 || readWord(req + 3) != 4) {
        return exception(fc, 2, reply);
    }
    const auto result = Bench::command(readWord(req + 6), readWord(req + 8), readSigned(req + 10));
    if (result == Bench::Reply::Drop) {
        return 0;
    }
    if (result == Bench::Reply::Rejected) {
        return exception(fc, 3, reply);
    }
    memcpy(reply, req, 5);
    return 5;
}

size_t rtuFrame(const uint8_t *req, size_t length, uint8_t *reply) {
    // unit 1 = ADW300 meter (read 0..3); unit 3 = cooling/dehumidifier (M5: read 0..3, write reg 3).
    if (length != 8 || (req[0] != 1 && req[0] != 3) ||
        modbusCrc(req, 6) != (req[6] | (static_cast<uint16_t>(req[7]) << 8))) {
        return 0;
    }
    reply[0] = req[0];
    size_t pduLength;
    const auto s = Bench::snapshot();
    if (req[0] == 3 && req[1] == 6) {
        if (readWord(req + 2) != 3 || !Bench::hvacCommand(readWord(req + 4))) {
            pduLength = exception(6, readWord(req + 2) != 3 ? 2 : 4, reply + 1);
        } else {
            memcpy(reply + 1, req + 1, 5);  // echo function, address, value
            pduLength = 5;
        }
    } else if (req[1] != 3) {
        pduLength = exception(req[1], 1, reply + 1);
    } else if (readWord(req + 2) || readWord(req + 4) != 4) {
        pduLength = exception(3, 2, reply + 1);
    } else if (req[0] == 3) {
        const uint16_t words[] = {static_cast<uint16_t>(s.cabTempDeci), static_cast<uint16_t>(s.humDeci),
                                  static_cast<uint16_t>(s.cooling | (s.dehum << 1) | (s.hvacFault << 2)),
                                  static_cast<uint16_t>(s.cooling | (s.dehum << 1))};
        pduLength = registers(words, reply + 1);
    } else {
        const uint16_t words[] = {hi(s.grid), lo(s.grid), s.sequence, static_cast<uint16_t>(s.sign)};
        pduLength = registers(words, reply + 1);
    }
    const size_t frameLength = 1 + pduLength;
    const uint16_t crc = modbusCrc(reply, frameLength);
    reply[frameLength] = crc & 0xff;
    reply[frameLength + 1] = crc >> 8;
    return frameLength + 2;
}
