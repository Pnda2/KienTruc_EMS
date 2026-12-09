#pragma once

#include <cstddef>
#include <cstdint>

uint16_t readWord(const uint8_t *bytes);
void writeWord(uint8_t *bytes, uint16_t value);
uint16_t modbusCrc(const uint8_t *bytes, size_t length);

// Returns an encoded PDU length, or zero when the connection should drop.
size_t tcpPdu(uint8_t unit, const uint8_t *request, size_t length, uint8_t *reply);
size_t rtuFrame(const uint8_t *request, size_t length, uint8_t *reply);
