/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#include "mcp_session.h"

#include <atomic>
#include <cctype>
#include <cerrno>
#include <cstdint>
#include <cstdio>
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
#include "platform_compat.h"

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
// One directory entry. The temporary name is the final name plus ".<pid>.<tid>.<seq>.tmp".
constexpr std::size_t FILE_NAME_MAX = 255;
// pid_t prints in at most 10 digits, libstdc++ thread::id is an unsigned long (20),
// and the sequence counter is a uint64_t (20).
constexpr std::size_t TEMP_SUFFIX_BUDGET = 1 + 10 + 1 + 20 + 1 + 20 + (sizeof(SESSION_TEMP_SUFFIX) - 1);
constexpr std::size_t MAX_FINAL_NAME = FILE_NAME_MAX - TEMP_SUFFIX_BUDGET;
constexpr std::size_t FNV128_HEX_LENGTH = 32;
constexpr char HASH_NAME_SEPARATOR = '~';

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

// FNV-1a 128-bit. Stable across processes; std::hash is not.
std::string Fnv1a128Hex(const std::string& key)
{
    constexpr unsigned __int128 offset =
        (static_cast<unsigned __int128>(0x6c62272e07bb0142ULL) << 64) | 0x62b821756295c58dULL;
    // 2^88 + 2^8 + 0x3b
    constexpr unsigned __int128 prime = (static_cast<unsigned __int128>(0x1000000ULL) << 64) | 0x13BULL;
    unsigned __int128 hash = offset;
    for (char ch : key) {
        hash ^= static_cast<unsigned char>(ch);
        hash *= prime;
    }
    std::string hex(FNV128_HEX_LENGTH, '0');
    for (std::size_t i = FNV128_HEX_LENGTH; i > 0; --i) {
        hex[i - 1] = HEX_DIGITS[static_cast<unsigned>(hash & LOW_NIBBLE_MASK)];
        hash >>= HIGH_NIBBLE_SHIFT;
    }
    return hex;
}

// Do not split a %XX escape. '%' is only written as the start of an escape.
std::size_t EncodedPrefixLength(const std::string& encoded, std::size_t maxLen)
{
    if (encoded.size() <= maxLen || maxLen == 0) {
        return encoded.size() <= maxLen ? encoded.size() : 0;
    }
    if (encoded[maxLen - 1] == '%') {
        return maxLen - 1;
    }
    constexpr std::size_t percentAndOneHex = 2;
    if (maxLen >= percentAndOneHex && encoded[maxLen - percentAndOneHex] == '%') {
        return maxLen - percentAndOneHex;
    }
    return maxLen;
}

std::string HashedFilename(const std::string& encoded, const std::string& key)
{
    const std::string hash = Fnv1a128Hex(key);
    const std::size_t reserved = 1 + hash.size() + (sizeof(SESSION_FILE_SUFFIX) - 1);
    const std::size_t prefixBudget = reserved < MAX_FINAL_NAME ? MAX_FINAL_NAME - reserved : 0;
    const std::size_t prefixLen = EncodedPrefixLength(encoded, prefixBudget);
    std::string name;
    name.reserve(prefixLen + reserved);
    name.append(encoded, 0, prefixLen);
    name.push_back(HASH_NAME_SEPARATOR);
    name += hash;
    name += SESSION_FILE_SUFFIX;
    if (name.size() > MAX_FINAL_NAME) {
        throw std::runtime_error("session state file name exceeds NAME_MAX");
    }
    return name;
}

// Short keys keep the percent-encoded name so files already on disk still load.
std::string FilenameForKey(const std::string& key)
{
    const std::string encoded = EncodeKeyForFilename(key);
    const std::string plain = encoded + SESSION_FILE_SUFFIX;
    if (plain.size() <= MAX_FINAL_NAME) {
        return plain;
    }
    return HashedFilename(encoded, key);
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

bool RetryFsync(int fd)
{
    int rc = -1;
    do {
        rc = Platform::FsyncFd(fd);
    } while (rc != 0 && errno == EINTR);
    return rc == 0;
}

void RemoveTempQuietly(const std::string& tempPath)
{
    std::error_code ignoreEc;
    std::filesystem::remove(tempPath, ignoreEc);
}

void AbortTempFile(int fd, const std::string& tempPath, const char* what)
{
    if (fd >= 0) {
        ::close(fd);
    }
    RemoveTempQuietly(tempPath);
    throw std::runtime_error(std::string(what) + tempPath);
}

// Create the temp file 0600 and exclusive so it is never world-readable, even briefly.
// fsync before close so rename cannot expose a file whose data is still in the page cache.
void WriteExclusiveTempFile(const std::string& tempPath, const std::string& content)
{
    const int fd = ::open(tempPath.c_str(), SESSION_TEMP_OPEN_FLAGS, SESSION_FILE_MODE);
    if (fd < 0) {
        throw std::runtime_error("Cannot open session state file for writing: " + tempPath);
    }
    if (!WriteAll(fd, content)) {
        AbortTempFile(fd, tempPath, "Cannot write session state file: ");
    }
    if (!RetryFsync(fd)) {
        AbortTempFile(fd, tempPath, "Cannot fsync session state file: ");
    }
    if (::close(fd) != 0) {
        AbortTempFile(-1, tempPath, "Cannot write session state file: ");
    }
}

void FsyncDirectory(const std::string& dir)
{
    const int fd = Platform::OpenDirectoryFd(dir.c_str());
    if (fd < 0) {
        throw std::runtime_error("Cannot open session state directory for fsync: " + dir);
    }
    const bool synced = RetryFsync(fd);
    const int closed = ::close(fd);
    if (!synced || closed != 0) {
        throw std::runtime_error("Cannot fsync session state directory: " + dir);
    }
}

// POSIX rename(2) replaces an existing file in the same directory atomically.
// This SDK is Linux/macOS only, so there is no MoveFileExW path. On failure
// the destination is left as it was; the caller removes the temporary file.
bool ReplaceSessionFile(const std::string& from, const std::string& to, std::error_code& ec)
{
    if (::rename(from.c_str(), to.c_str()) != 0) {
        const int savedErrno = errno;
        ec = std::error_code(savedErrno, std::generic_category());
        return false;
    }
    ec.clear();
    return true;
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
    return (std::filesystem::path(dir_) / FilenameForKey(key)).string();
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

    if (ReplaceSessionFile(tempPath, path, ec)) {
        RestrictPathPermissions(path, SESSION_FILE_PERMS);
        FsyncDirectory(dir_);
        return;
    }
    RemoveTempQuietly(tempPath);
    const std::string message = "Cannot replace session state file " + path + ": " + ec.message();
    MCP_LOG(MCP_LOG_LEVEL_ERROR, message);
    throw std::runtime_error(message);
}

} // namespace Mcp
