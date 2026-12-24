/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

/*
 * fuzz_sse_parse.cpp — A2A cpp-sdk SSE 行解析 harness
 *
 * 目标函数：A2A::Http::ParseSseLine（src/shared/http_common.cpp）
 * 客户端通过流式响应（text/event-stream）接收任务事件，SSE 行直接来自
 * 远端服务器。harness 将输入按行切分后逐行喂给解析器，模拟真实
 * SSE 事件累积流程：event/id/data 字段持续追加，空行触发事件完成。
 *
 * 崩溃判定：libFuzzer + ASan。ParseSseLine 对任意行返回 false/true 均
 * 属正常协议行为，不视为崩溃。
 */

#include <cstddef>
#include <cstdint>
#include <string>

#include "http_common.h"

namespace {

// 与 jsonrpc_transport_impl 的 SSE 分帧一致：'\n' 分行，'\r' 结尾剥离
std::string NextLine(const std::string& buffer, std::size_t& start, bool& hasMore)
{
    const std::size_t pos = buffer.find('\n', start);
    const std::size_t end = (pos == std::string::npos) ? buffer.size() : pos;
    std::string line = buffer.substr(start, end - start);
    if (!line.empty() && line.back() == '\r') {
        line.pop_back();
    }
    hasMore = (pos != std::string::npos);
    start = (pos == std::string::npos) ? buffer.size() + 1 : pos + 1;
    return line;
}

} // namespace

extern "C" int LLVMFuzzerTestOneInput(const uint8_t* data, size_t size)
{
    if (size == 0) {
        return 0;
    }
    std::string buffer(data, data + size);

    A2A::Http::ServerSentEvent sseEvent;
    std::size_t cursor = 0;
    bool hasMore = true;
    // 上限保护：最坏情况下每两个字节产生一次追加（"data:"+1字符），防止 O(n^2) 拖垮 fuzz 吞吐
    int maxLines = 4096;
    while (hasMore && maxLines-- > 0) {
        const std::string line = NextLine(buffer, cursor, hasMore);
        if (A2A::Http::ParseSseLine(line, sseEvent)) {
            // 事件完成：重置后继续处理后续事件
            sseEvent = A2A::Http::ServerSentEvent();
        }
    }
    return 0;
}
