/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#include "mcp_session.h"

#include <cctype>
#include <filesystem>
#include <fstream>
#include <stdexcept>
#include <system_error>
#include <utility>

#include "mcp_log.h"

namespace Mcp {

namespace {
constexpr char SESSION_FILE_SUFFIX[] = ".json";
constexpr char SESSION_TEMP_SUFFIX[] = ".tmp";

bool IsKeyChar(char c)
{
    auto uc = static_cast<unsigned char>(c);
    return std::isalnum(uc) != 0 || c == '-' || c == '_' || c == '.';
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
    std::string name;
    if (key.empty()) {
        name = "default";
    } else {
        for (char c : key) {
            name.push_back(IsKeyChar(c) ? c : '_');
        }
    }
    return (std::filesystem::path(dir_) / (name + SESSION_FILE_SUFFIX)).string();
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
    const std::string tempPath = path + SESSION_TEMP_SUFFIX;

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
    if (ec) {
        std::filesystem::remove(tempPath, ec);
        throw std::runtime_error("Cannot replace session state file " + path + ": " + ec.message());
    }
}

} // namespace Mcp
