/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#include "mcp_session.h"

#include <atomic>
#include <cctype>
#include <cerrno>
#include <cstdint>
#include <fcntl.h>
#include <filesystem>
#include <fstream>
#include <sstream>
#include <stdexcept>
#include <string>
#include <sys/stat.h>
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
constexpr int SESSION_TEMP_OPEN_FLAGS = O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC;
constexpr mode_t SESSION_FILE_MODE = S_IRUSR | S_IWUSR;
constexpr std::filesystem::perms SESSION_DIR_PERMS = std::filesystem::perms::owner_all;
constexpr std::filesystem::perms SESSION_FILE_PERMS =
    std::filesystem::perms::owner_read | std::filesystem::perms::owner_write;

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

void RestrictPathPermissions(const std::filesystem::path& path, std::filesystem::perms perms)
{
    std::error_code ec;
    std::filesystem::permissions(path, perms, std::filesystem::perm_options::replace, ec);
    if (ec) {
        throw std::runtime_error("Cannot set permissions on " + path.string() + ": " + ec.message());
    }
}

bool WriteAll(int fd, const std::string& content)
{
    const char* data = content.data();
    std::size_t left = content.size();
    while (left > 0) {
        const ssize_t written = ::write(fd, data, left);
        if (written < 0) {
            if (errno == EINTR) {
                continue;
            }
            return false;
        }
        data += static_cast<std::size_t>(written);
        left -= static_cast<std::size_t>(written);
    }
    return true;
}

// Create the temp file 0600 and exclusive so it is never world-readable, even briefly.
void WriteExclusiveTempFile(const std::string& tempPath, const std::string& content)
{
    const int fd = ::open(tempPath.c_str(), SESSION_TEMP_OPEN_FLAGS, SESSION_FILE_MODE);
    if (fd < 0) {
        throw std::runtime_error("Cannot open session state file for writing: " + tempPath);
    }
    const bool written = WriteAll(fd, content);
    const int closed = ::close(fd);
    if (!written || closed != 0) {
        std::error_code ignoreEc;
        std::filesystem::remove(tempPath, ignoreEc);
        throw std::runtime_error("Cannot write session state file: " + tempPath);
    }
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
    if (ec) {
        throw std::runtime_error("Cannot create session state directory " + dir_ + ": " + ec.message());
    }
    RestrictPathPermissions(dir_, SESSION_DIR_PERMS);

    WriteExclusiveTempFile(tempPath, nlohmann::json(state).dump() + "\n");

    std::filesystem::rename(tempPath, path, ec);
    if (!ec) {
        RestrictPathPermissions(path, SESSION_FILE_PERMS);
        return;
    }
    std::error_code ignoreEc;
    if (!std::filesystem::exists(tempPath, ignoreEc)) {
        // Another Save already moved this temp file into place.
        RestrictPathPermissions(path, SESSION_FILE_PERMS);
        return;
    }
    std::filesystem::remove(tempPath, ignoreEc);
    throw std::runtime_error("Cannot replace session state file " + path + ": " + ec.message());
}

} // namespace Mcp
