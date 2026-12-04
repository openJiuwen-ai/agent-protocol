/*
 * fuzz_http_parse.cpp — A2A cpp-sdk HTTP 报文头/体解析 harness
 *
 * 目标函数：A2A::Http::ParseHeadersAndBody（src/shared/http_common.cpp）
 * 该函数是 HTTP 服务器/客户端共享的报文解析入口，直接处理来自网络的对端字节。
 * 调用方式与 http_server.cpp 真实路径一致：先在缓冲区中定位 "\r\n\r\n"，
 * 再把整段报文交给解析器。
 *
 * 崩溃判定：libFuzzer + ASan 捕获内存越界/越界读/UAF 等；任何非预期异常
 * 不属于崩溃（解析器约定失败时返回 false）。
 */

#include <cstddef>
#include <cstdint>
#include <cstdlib>
#include <string>
#include <unordered_map>

#include "http_common.h"

extern "C" int LLVMFuzzerTestOneInput(const uint8_t* data, size_t size)
{
    if (size == 0) {
        return 0;
    }
    std::string buffer(reinterpret_cast<const char*>(data), size);

    // 与真实传输层一致：以 "\r\n\r\n" 作为头/体分隔定位点
    const std::size_t headerEnd = buffer.find("\r\n\r\n");

    std::unordered_map<std::string, std::string> headers;
    std::string body;
    std::size_t consumedBytes = 0;
    A2A::Http::HttpParseStatus status = A2A::Http::HttpParseStatus::INCOMPLETE;

    (void)A2A::Http::ParseHeadersAndBody(buffer, headerEnd, headers, body, consumedBytes, &status);

    // 不变量：解析成功时 consumedBytes 必须落在 [bodyStart, buffer.size()] 内
    if (status == A2A::Http::HttpParseStatus::COMPLETE) {
        if (consumedBytes < 4 || consumedBytes > buffer.size()) {
            // 消费长度越界说明解析器写坏了输出参数，视为 bug
            std::abort();
        }
    }
    return 0;
}
