/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

/*
 * fuzz_http_parse.cpp — MCP cpp-sdk HTTP 报文头/体解析 harness
 *
 * 目标函数：Mcp::Http::ParseHeadersAndBody（MCP/cpp-sdk/src/shared/http_common.cpp）
 * 生产调用链：MCP client 收到响应后由 ParseHttpResponse
 * （src/client/http_client.cpp，先做状态行解析）委托本函数完成头体切分、
 * Content-Length 校验与 Transfer-Encoding 拒绝。
 * 调用方式与真实路径一致：先在缓冲区中定位 "\r\n\r\n"，再把整段报文交给解析器
 * （状态行解析为平凡 getline 切分，不在 harness 覆盖范围内）。
 *
 * 崩溃判定：libFuzzer + ASan 捕获内存越界/越界读/UAF 等；任何非预期异常
 * 不属于崩溃（解析器约定失败时返回 false）。
 */

#include <cstddef>
#include <cstdint>
#include <cstdlib>
#include <string>
#include <unordered_map>

#include "shared/http_common.h"

namespace {

// "\r\n\r\n" 的字节长度：COMPLETE 分支下 consumedBytes 的最小合法值
constexpr std::size_t HTTP_DELIMITER_LEN = 4;

} // namespace

extern "C" int LLVMFuzzerTestOneInput(const uint8_t* data, size_t size)
{
    if (size == 0) {
        return 0;
    }
    std::string buffer(data, data + size);

    // 与真实传输层一致：以 "\r\n\r\n" 作为头/体分隔定位点
    const std::size_t headerEnd = buffer.find("\r\n\r\n");

    std::unordered_map<std::string, std::string> headers;
    std::string body;
    std::size_t consumedBytes = 0;
    Mcp::Http::HttpParseStatus status = Mcp::Http::HttpParseStatus::INCOMPLETE;

    (void)Mcp::Http::ParseHeadersAndBody(buffer, headerEnd, headers, body, consumedBytes, &status);

    // 不变量：解析成功时 consumedBytes 必须落在 [bodyStart, buffer.size()] 内
    if (status == Mcp::Http::HttpParseStatus::COMPLETE) {
        if (consumedBytes < HTTP_DELIMITER_LEN || consumedBytes > buffer.size()) {
            // 消费长度越界说明解析器写坏了输出参数，视为 bug
            std::abort();
        }
    }
    return 0;
}
