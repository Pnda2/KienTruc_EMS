#pragma once

#include <cstdint>

namespace Board {
constexpr int Do3 = 27;
constexpr int Led = 2;
constexpr int RtuRx = 25;
constexpr int RtuTx = 26;
constexpr int RtuRe = 4;   // /RE: LOW = receive, HIGH = disable receiver during TX.
constexpr int RtuDe = 5;   // RTS -> DE. Use -1 for automatic direction.
constexpr uint16_t TcpPort = 502;
}
