#include "transport.h"
#include "bench.h"
#include "board_config.h"
#include "protocol.h"

#include <Arduino.h>
#include <atomic>
#include <cerrno>
#include <cstring>
#include <driver/uart.h>
#include <lwip/sockets.h>

namespace {
constexpr size_t MaxAdu = 260;
constexpr uint32_t TcpIdleMs = 500;
QueueHandle_t uartEvents = nullptr;
int listener = -1;

struct Client {
    int fd = -1;
    uint32_t lastActivity = 0;
    uint8_t rx[MaxAdu];
    size_t used = 0;
    uint8_t tx[MaxAdu];
    size_t sent = 0;
    size_t ready = 0;
};

Client clients[8];
std::atomic_bool selfTestBusy{false};

void closeClient(Client &client) {
    if (client.fd >= 0) {
        lwip_close(client.fd);
        client.fd = -1;
    }
    client.used = client.sent = client.ready = 0;
}

bool startTcp() {
    listener = lwip_socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (listener < 0) {
        return false;
    }
    const int option = 1;
    lwip_setsockopt(listener, SOL_SOCKET, SO_REUSEADDR, &option, sizeof(option));
    sockaddr_in address{};
    address.sin_family = AF_INET;
    address.sin_port = htons(Board::TcpPort);
    address.sin_addr.s_addr = htonl(INADDR_ANY);
    if (lwip_fcntl(listener, F_SETFL, O_NONBLOCK) < 0 ||
        lwip_bind(listener, reinterpret_cast<sockaddr *>(&address), sizeof(address)) < 0 ||
        lwip_listen(listener, 8) < 0) {
        lwip_close(listener);
        listener = -1;
        return false;
    }
    Serial.printf("Modbus TCP ready port=%u clients=%u\n", Board::TcpPort, 8);
    return true;
}

bool wouldBlock() {
    return errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR;
}

void service(Client &client, uint32_t now) {
    if (client.fd < 0) {
        return;
    }
    if (now - client.lastActivity >= TcpIdleMs) {
        closeClient(client);
        return;
    }
    if (client.ready) {
        const int n = lwip_send(client.fd, client.tx + client.sent, client.ready - client.sent, MSG_DONTWAIT);
        if (n > 0) {
            client.lastActivity = now;
            client.sent += n;
            if (client.sent == client.ready) {
                client.sent = client.ready = 0;
            }
        } else if (n == 0 || !wouldBlock()) {
            closeClient(client);
        }
        return;
    }
    if (client.used < MaxAdu) {
        const int n = lwip_recv(client.fd, client.rx + client.used, MaxAdu - client.used, MSG_DONTWAIT);
        if (n > 0) {
            client.used += n;
            client.lastActivity = now;
        } else if ((n == 0 && !client.used) || (n < 0 && !wouldBlock())) {
            closeClient(client);
            return;
        }
    }
    if (client.used < 7) {
        return;
    }
    const uint16_t length = readWord(client.rx + 4);
    if (readWord(client.rx + 2) || length < 2 || length > 254) {
        closeClient(client);
        return;
    }
    const size_t frame = 6 + length;
    if (client.used < frame) {
        return;
    }
    const size_t pdu = tcpPdu(client.rx[6], client.rx + 7, length - 1, client.tx + 7);
    if (!pdu) {
        closeClient(client);
        return;
    }
    memcpy(client.tx, client.rx, 7);
    writeWord(client.tx + 4, pdu + 1);
    client.ready = 7 + pdu;
    client.used -= frame;
    memmove(client.rx, client.rx + frame, client.used);
}

void rtuTask(void *) {
    uint8_t rx[256];
    size_t used = 0;
    bool invalid = false;
    uart_event_t event;
    for (;;) {
        if (xQueueReceive(uartEvents, &event, portMAX_DELAY) != pdTRUE) {
            continue;
        }
        if (event.type == UART_DATA) {
            size_t left = event.size;
            uint8_t chunk[64];
            while (left) {
                const size_t limit = left < sizeof(chunk) ? left : sizeof(chunk);
                const int n = uart_read_bytes(UART_NUM_2, chunk, limit, 0);
                if (n <= 0) {
                    invalid = true;
                    break;
                }
                if (!invalid && used + n <= sizeof(rx)) {
                    memcpy(rx + used, chunk, n);
                    used += n;
                } else {
                    invalid = true;
                }
                left -= n;
            }
            // UART RX timeout marks the RTU frame boundary after >= 3.5 characters.
            if (event.timeout_flag) {
                uint8_t reply[13];
                const size_t length = invalid ? 0 : rtuFrame(rx, used, reply);
                used = 0;
                invalid = false;
                if (length) {
                    if (Board::RtuRe >= 0) {
                        digitalWrite(Board::RtuRe, HIGH);
                    }
                    uart_write_bytes(UART_NUM_2, reply, length);
                    uart_wait_tx_done(UART_NUM_2, pdMS_TO_TICKS(40));
                    if (Board::RtuRe >= 0) {
                        digitalWrite(Board::RtuRe, LOW);
                    }
                }
            }
        } else if (event.type == UART_FIFO_OVF || event.type == UART_BUFFER_FULL ||
                   event.type == UART_PARITY_ERR || event.type == UART_FRAME_ERR ||
                   event.type == UART_BREAK) {
            uart_flush_input(UART_NUM_2);
            xQueueReset(uartEvents);
            used = 0;
            invalid = false;
        }
    }
}

bool loopbackRequest(uint8_t unit, const uint8_t *pdu, size_t length,
                     uint8_t *response, size_t expected) {
    const int fd = lwip_socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (fd < 0) {
        return false;
    }
    const timeval limit{0, 400000};
    lwip_setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &limit, sizeof(limit));
    lwip_setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &limit, sizeof(limit));
    sockaddr_in address{};
    address.sin_family = AF_INET;
    address.sin_port = htons(Board::TcpPort);
    address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    uint8_t request[21]{0x7a, unit, 0, 0, 0, static_cast<uint8_t>(length + 1), unit};
    memcpy(request + 7, pdu, length);
    uint8_t reply[33];
    size_t received = 0;
    if (lwip_connect(fd, reinterpret_cast<sockaddr *>(&address), sizeof(address)) == 0 &&
        lwip_send(fd, request, length + 7, 0) == static_cast<int>(length + 7)) {
        while (received < expected + 7) {
            const int count = lwip_recv(fd, reply + received, expected + 7 - received, 0);
            if (count <= 0) {
                break;
            }
            received += count;
        }
    }
    lwip_close(fd);
    if (received != expected + 7 || reply[0] != 0x7a || reply[1] != unit ||
        readWord(reply + 2) || readWord(reply + 4) != expected + 1 || reply[6] != unit) {
        return false;
    }
    memcpy(response, reply + 7, expected);
    return true;
}

void selfTest(void *) {
    bool ok = true;
    const uint8_t counts[] = {12, 10, 1};
    uint8_t response[26];
    for (uint8_t unit = 1; unit <= 3; ++unit) {
        const uint8_t count = counts[unit - 1];
        const uint8_t read[] = {3, 0, 0, 0, count};
        ok &= loopbackRequest(unit, read, sizeof(read), response, 2 + count * 2) &&
            response[0] == 3 && response[1] == count * 2;
    }
    const auto before = Bench::snapshot();
    if (!before.do3 && !before.bypass) {
        const uint8_t start[] = {16, 0, 32, 0, 4, 8, 0x7a, 0x00, 0, 1, 0, 0, 0, 0};
        const bool rejected = loopbackRequest(1, start, sizeof(start), response, 2) &&
            response[0] == 0x90 && response[1] == 3;
        const auto after = Bench::snapshot();
        if (after.running) {
            Bench::command(0x7a01, 0, 0);
        }
        ok &= rejected && !after.running && after.echo == before.echo;
    } else {
        ok = false;
    }
    // Check the firmware RTU encoder independently of the A/B wiring.
    const uint8_t rtuRead[] = {1, 3, 0, 0, 0, 4, 0x44, 0x09};
    uint8_t rtuReply[13];
    const bool rtuOk = rtuFrame(rtuRead, sizeof(rtuRead), rtuReply) == sizeof(rtuReply) &&
        rtuReply[0] == 1 && rtuReply[1] == 3 && rtuReply[2] == 8 &&
        modbusCrc(rtuReply, 11) == (rtuReply[11] | (static_cast<uint16_t>(rtuReply[12]) << 8));
    Serial.printf("SELFTEST tcp_loopback=%s rtu_codec=%s\n", ok ? "PASS" : "FAIL", rtuOk ? "PASS" : "FAIL");
    selfTestBusy = false;
    vTaskDelete(nullptr);
}
}

bool startLoopbackCheck() {
    if (listener < 0 || selfTestBusy.exchange(true)) {
        return false;
    }
    if (xTaskCreate(selfTest, "bench-selftest", 4096, nullptr, 2, nullptr) == pdPASS) {
        return true;
    }
    selfTestBusy = false;
    return false;
}

void pollTcp(bool connected) {
    if (!connected) {
        if (listener >= 0) {
            lwip_close(listener);
            listener = -1;
            for (auto &client : clients) {
                closeClient(client);
            }
        }
        return;
    }
    static uint32_t lastAttempt = 0;
    const uint32_t now = millis();
    if (listener < 0) {
        if (lastAttempt && now - lastAttempt < 1000) {
            return;
        }
        lastAttempt = now;
        if (!startTcp()) {
            return;
        }
    }
    for (auto &client : clients) {
        service(client, now);
    }
    for (auto &client : clients) {
        if (client.fd >= 0) {
            continue;
        }
        const int fd = lwip_accept(listener, nullptr, nullptr);
        if (fd < 0) {
            break;
        }
        if (lwip_fcntl(fd, F_SETFL, O_NONBLOCK) < 0) {
            lwip_close(fd);
            continue;
        }
        client.fd = fd;
        client.lastActivity = now;
    }
}

bool startRtu() {
    if (Board::RtuRe >= 0) {
        pinMode(Board::RtuRe, OUTPUT);
        digitalWrite(Board::RtuRe, LOW);
    }
    uart_config_t config{};
    config.baud_rate = 9600;
    config.data_bits = UART_DATA_8_BITS;
    config.parity = UART_PARITY_EVEN;
    config.stop_bits = UART_STOP_BITS_1;
    config.flow_ctrl = UART_HW_FLOWCTRL_DISABLE;
    config.source_clk = UART_SCLK_APB;
    if (uart_driver_install(UART_NUM_2, 512, 0, 16, &uartEvents, 0) != ESP_OK) {
        return false;
    }
    const bool ready = uart_param_config(UART_NUM_2, &config) == ESP_OK &&
        uart_set_pin(UART_NUM_2, Board::RtuTx, Board::RtuRx, Board::RtuDe, UART_PIN_NO_CHANGE) == ESP_OK &&
        uart_set_rx_timeout(UART_NUM_2, 4) == ESP_OK &&
        (Board::RtuDe < 0 || uart_set_mode(UART_NUM_2, UART_MODE_RS485_HALF_DUPLEX) == ESP_OK) &&
        xTaskCreate(rtuTask, "modbus-rtu", 4096, nullptr, 3, nullptr) == pdPASS;
    if (!ready) {
        uart_driver_delete(UART_NUM_2);
    }
    return ready;
}
