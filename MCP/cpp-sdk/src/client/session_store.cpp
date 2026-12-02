/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#include "mcp_session.h"

#include <atomic>
#include <cctype>
#include <cstdint>
#include <filesystem>
#include <fstream>
#include <sstream>
#include <stdexcept>
#include <system_error>
#include <thread>
#include <unistd.h>
#include <utility>

#include "mcp_log.h"

namespace Mcp {

namespace {
constexpr char SESSION_FILE_SUFFIX[] = ".json";
constexpr char SESSION_TEMP_SUFFIX[] = ".tmp";
constexpr char HEX_DIGITS[] = "0123456789ABCDEF";
constexpr int HIGH_NIBBLE_SHIFT = 4;
constexpr unsigned char LOW_NIBBLE_MASK = 0x0F;

bool IsKeyChar(char c)
{
    auto uc = static_cast<unsigned char>(c);
    return std::isalnum(uc) != 0 || c == '-' || c == '_' || c == '.';
}

// Percent-encode so distinct keys cannot collapse onto one filename.
std::string EncodeKeyForFilename(const std::string& key)
{
    if (key.empty()) {
        return "default";
    }
    std::string name;
    name.reserve(key.size());
    for (char c : key) {
        if (IsKeyChar(c)) {
            name.push_back(c);
            continue;
        }
        auto uc = static_cast<unsigned char>(c);
        name.push_back('%');
        name.push_back(HEX_DIGITS[uc >> HIGH_NIBBLE_SHIFT]);
        name.push_back(HEX_DIGITS[uc & LOW_NIBBLE_MASK]);
    }
    return name;
}

std::string UniqueTempPath(const std::string& path)
{
    static std::atomic<uint64_t> seq{0};
    std::ostringstream oss;
    oss << path << '.' << ::getpid() << '.' << std::this_thread::get_id() << '.' <<
        seq.fetch_add(1, std::memory_order_relaxed) << SESSION_TEMP_SUFFIX;
    return oss.str();
}
} // anonymous namespace

FileSessionStore::FileSessionStore(std::string dir) : dir_(std::move(dir))
{
    if (dir_.empty()) {
        throw std::invalid_argument("FileSessionStore requires a directory");
    }
}

std::string FileSessionStore::PathFor(const std::string& key) const
{
    return (std::filesystem::path(dir_) / (EncodeKeyForFilename(key) + SESSION_FILE_SUFFIX)).string();
}

std::vector<SessionState> FileSessionStore::Load(const std::string& key)
{
    const std::string path = PathFor(key);
    std::ifstream in(path);
    if (!in.is_open()) {
        return {};
    }

    try {
        nlohmann::json j;
        in >> j;
        SessionState state;
        j.get_to(state);
        return {std::move(state)};
    } catch (const std::exception& e) {
        MCP_LOG(MCP_LOG_LEVEL_WARN, "Ignoring session state file " + path + ": " + e.what());
        return {};
    }
}

void FileSessionStore::Save(const std::string& key, const SessionState& state)
{
    const std::string path = PathFor(key);
    const std::string tempPath = UniqueTempPath(path);

    std::error_code ec;
    std::filesystem::create_directories(dir_, ec);

    {
        std::ofstream out(tempPath, std::ios::trunc);
        if (!out.is_open()) {
            throw std::runtime_error("Cannot open session state file for writing: " + tempPath);
        }
        out << nlohmann::json(state).dump() << '\n';
        out.close();
        if (out.fail()) {
            std::filesystem::remove(tempPath, ec);
            throw std::runtime_error("Cannot write session state file: " + tempPath);
        }
    }

    std::filesystem::rename(tempPath, path, ec);
    if (!ec) {
        return;
    }
    std::error_code ignoreEc;
    if (!std::filesystem::exists(tempPath, ignoreEc)) {
        // Another Save already moved this temp file into place.
        return;
    }
    std::filesystem::remove(tempPath, ignoreEc);
    throw std::runtime_error("Cannot replace session state file " + path + ": " + ec.message());
}

} // namespace Mcp
