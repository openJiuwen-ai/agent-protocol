/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#include "client/agent_card_signature.h"

#include <algorithm>
#include <cstdint>
#include <memory>
#include <stdexcept>
#include <vector>

#include <nlohmann/json.hpp>
#include <openssl/bio.h>
#include <openssl/bn.h>
#include <openssl/ecdsa.h>
#include <openssl/evp.h>
#include <openssl/pem.h>

#include "jsonrpc.h"

namespace A2A::Client {

namespace {

using Byte = unsigned char;

constexpr int BASE64_ALPHABET_SIZE = 64;
constexpr size_t BASE64_GROUP_BYTES = 3;
constexpr size_t BASE64_GROUP_CHARS = 4;
constexpr uint32_t BASE64_MASK = 0x3F;
constexpr int BASE64_SHIFT_18 = 18;
constexpr int BASE64_SHIFT_12 = 12;
constexpr int BASE64_SHIFT_6 = 6;
constexpr int BYTE_BITS = 8;
constexpr int BYTE_MASK = 0xFF;
constexpr size_t UTF8_WIDTH_2 = 2;
constexpr size_t UTF8_WIDTH_3 = 3;
constexpr size_t UTF8_WIDTH_4 = 4;
constexpr uint32_t UTF8_CONT_SHIFT = 6;
constexpr uint32_t UTF8_CONT_MASK = 0x3F;
constexpr uint32_t UTF8_2BYTE_PREFIX = 0xC0;
constexpr uint32_t UTF8_3BYTE_PREFIX = 0xE0;
constexpr uint32_t UTF8_4BYTE_PREFIX = 0xF0;
constexpr uint32_t UTF8_2BYTE_VALUE_MASK = 0x1F;
constexpr uint32_t UTF8_3BYTE_VALUE_MASK = 0x0F;
constexpr uint32_t UTF8_4BYTE_VALUE_MASK = 0x07;
constexpr uint32_t UTF8_CONT_VALUE_MASK = 0x3F;
constexpr uint32_t UTF16_HIGH_SURROGATE_SHIFT = 10;
constexpr int HEX_SHIFT = 4;
constexpr int HEX_MASK = 0xF;
constexpr size_t ES256_SIGNATURE_BYTES = 64;
constexpr size_t ES256_COORDINATE_BYTES = 32;
constexpr int SIGNATURE_TYPE_ES256 = 1;

std::vector<Byte> Base64UrlDecode(const std::string& input)
{
    static constexpr int kInvalid = -1;
    int8_t table[256];
    std::fill(std::begin(table), std::end(table), static_cast<int8_t>(kInvalid));
    const std::string alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
    for (size_t i = 0; i < BASE64_ALPHABET_SIZE; ++i) {
        table[static_cast<unsigned char>(alphabet[i])] = static_cast<int8_t>(i);
    }
    std::vector<Byte> output;
    output.reserve(input.size() * BASE64_GROUP_BYTES / BASE64_GROUP_CHARS);
    uint32_t buffer = 0;
    int bits = 0;
    for (const char ch : input) {
        if (ch == '=') {
            break;
        }
        const unsigned char uch = static_cast<unsigned char>(ch);
        if (table[uch] == kInvalid) {
            throw std::runtime_error("invalid base64url character");
        }
        buffer = (buffer << BASE64_SHIFT_6) | static_cast<uint32_t>(table[uch]);
        bits += BASE64_SHIFT_6;
        if (bits >= BYTE_BITS) {
            bits -= BYTE_BITS;
            output.push_back(static_cast<Byte>((buffer >> bits) & BYTE_MASK));
        }
    }
    return output;
}

std::string Base64UrlEncode(const std::vector<Byte>& input)
{
    static constexpr char kAlphabet[] =
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
    std::string output;
    output.reserve((input.size() * BASE64_GROUP_CHARS + BASE64_GROUP_BYTES - 1) / BASE64_GROUP_BYTES);
    size_t i = 0;
    while (i + BASE64_GROUP_BYTES <= input.size()) {
        const uint32_t value = (static_cast<uint32_t>(input[i]) << 16) |
            (static_cast<uint32_t>(input[i + 1]) << BYTE_BITS) | input[i + 2];
        output.push_back(kAlphabet[(value >> BASE64_SHIFT_18) & BASE64_MASK]);
        output.push_back(kAlphabet[(value >> BASE64_SHIFT_12) & BASE64_MASK]);
        output.push_back(kAlphabet[(value >> BASE64_SHIFT_6) & BASE64_MASK]);
        output.push_back(kAlphabet[value & BASE64_MASK]);
        i += BASE64_GROUP_BYTES;
    }
    if (i < input.size()) {
        uint32_t value = static_cast<uint32_t>(input[i]) << 16;
        if (i + 1 < input.size()) {
            value |= static_cast<uint32_t>(input[i + 1]) << BYTE_BITS;
        }
        output.push_back(kAlphabet[(value >> BASE64_SHIFT_18) & BASE64_MASK]);
        output.push_back(kAlphabet[(value >> BASE64_SHIFT_12) & BASE64_MASK]);
        if (i + 1 < input.size()) {
            output.push_back(kAlphabet[(value >> BASE64_SHIFT_6) & BASE64_MASK]);
        }
    }
    return output;
}

std::string Base64UrlEncode(const std::string& input)
{
    return Base64UrlEncode(std::vector<Byte>(input.begin(), input.end()));
}

std::vector<uint16_t> Utf8ToUtf16(const std::string& text)
{
    std::vector<uint16_t> units;
    size_t i = 0;
    while (i < text.size()) {
        const unsigned char first = static_cast<unsigned char>(text[i]);
        uint32_t codePoint = 0;
        size_t width = 1;
        if (first < 0x80) {
            codePoint = first;
        } else if ((first & UTF8_3BYTE_PREFIX) == UTF8_2BYTE_PREFIX) {
            codePoint = first & UTF8_2BYTE_VALUE_MASK;
            width = UTF8_WIDTH_2;
        } else if ((first & UTF8_4BYTE_PREFIX) == UTF8_3BYTE_PREFIX) {
            codePoint = first & UTF8_3BYTE_VALUE_MASK;
            width = UTF8_WIDTH_3;
        } else {
            codePoint = first & UTF8_4BYTE_VALUE_MASK;
            width = UTF8_WIDTH_4;
        }
        if (i + width > text.size()) {
            codePoint = first;
            width = 1;
        } else {
            for (size_t j = 1; j < width; ++j) {
                codePoint = (codePoint << UTF8_CONT_SHIFT) |
                    (static_cast<unsigned char>(text[i + j]) & UTF8_CONT_VALUE_MASK);
            }
        }
        if (codePoint <= 0xFFFF) {
            units.push_back(static_cast<uint16_t>(codePoint));
        } else if (codePoint <= 0x10FFFF) {
            const uint32_t adjusted = codePoint - 0x10000;
            units.push_back(static_cast<uint16_t>(0xD800 + (adjusted >> UTF16_HIGH_SURROGATE_SHIFT)));
            units.push_back(static_cast<uint16_t>(0xDC00 + (adjusted & 0x3FF)));
        }
        i += width;
    }
    return units;
}

bool Utf16Less(const std::string& left, const std::string& right)
{
    const std::vector<uint16_t> lhs = Utf8ToUtf16(left);
    const std::vector<uint16_t> rhs = Utf8ToUtf16(right);
    return std::lexicographical_compare(lhs.begin(), lhs.end(), rhs.begin(), rhs.end());
}

void AppendEscapedString(std::string& output, const std::string& value)
{
    output.push_back('"');
    for (const char ch : value) {
        const unsigned char uch = static_cast<unsigned char>(ch);
        switch (ch) {
            case '"': output += "\\\""; break;
            case '\\': output += "\\\\"; break;
            case '\b': output += "\\b"; break;
            case '\f': output += "\\f"; break;
            case '\n': output += "\\n"; break;
            case '\r': output += "\\r"; break;
            case '\t': output += "\\t"; break;
            default:
                if (uch < 0x20) {
                    static constexpr char kHex[] = "0123456789abcdef";
                    output += "\\u00";
                    output.push_back(kHex[(uch >> HEX_SHIFT) & HEX_MASK]);
                    output.push_back(kHex[uch & HEX_MASK]);
                } else {
                    output.push_back(ch);
                }
                break;
        }
    }
    output.push_back('"');
}

void AppendCanonicalJson(std::string& output, const nlohmann::json& value)
{
    if (value.is_null()) {
        output += "null";
    } else if (value.is_boolean()) {
        output += value.get<bool>() ? "true" : "false";
    } else if (value.is_number_integer()) {
        output += std::to_string(value.get<int64_t>());
    } else if (value.is_number_unsigned()) {
        output += std::to_string(value.get<uint64_t>());
    } else if (value.is_number_float()) {
        output += value.dump();
    } else if (value.is_string()) {
        AppendEscapedString(output, value.get<std::string>());
    } else if (value.is_array()) {
        output.push_back('[');
        bool first = true;
        for (const auto& item : value) {
            if (!first) {
                output.push_back(',');
            }
            first = false;
            AppendCanonicalJson(output, item);
        }
        output.push_back(']');
    } else if (value.is_object()) {
        std::vector<std::string> keys;
        keys.reserve(value.size());
        for (auto it = value.begin(); it != value.end(); ++it) {
            keys.push_back(it.key());
        }
        std::sort(keys.begin(), keys.end(), Utf16Less);
        output.push_back('{');
        bool first = true;
        for (const auto& key : keys) {
            if (!first) {
                output.push_back(',');
            }
            first = false;
            AppendEscapedString(output, key);
            output.push_back(':');
            AppendCanonicalJson(output, value.at(key));
        }
        output.push_back('}');
    }
}

std::unique_ptr<EVP_PKEY, decltype(&EVP_PKEY_free)> LoadPublicKey(const std::string& pem, std::string& errorInfo)
{
    BIO* bio = BIO_new_mem_buf(pem.data(), static_cast<int>(pem.size()));
    if (bio == nullptr) {
        errorInfo = "failed to allocate public key buffer";
        return {nullptr, EVP_PKEY_free};
    }
    EVP_PKEY* key = PEM_read_bio_PUBKEY(bio, nullptr, nullptr, nullptr);
    BIO_free(bio);
    if (key == nullptr) {
        errorInfo = "invalid trusted public key PEM";
        return {nullptr, EVP_PKEY_free};
    }
    return {key, EVP_PKEY_free};
}

std::vector<Byte> EcdsaRawToDer(const std::vector<Byte>& raw)
{
    if (raw.size() != ES256_SIGNATURE_BYTES) {
        throw std::runtime_error("ES256 signature must be 64 bytes");
    }
    ECDSA_SIG* sig = ECDSA_SIG_new();
    if (sig == nullptr) {
        throw std::runtime_error("failed to allocate ECDSA signature");
    }
    BIGNUM* r = BN_bin2bn(raw.data(), ES256_COORDINATE_BYTES, nullptr);
    BIGNUM* s = BN_bin2bn(raw.data() + ES256_COORDINATE_BYTES, ES256_COORDINATE_BYTES, nullptr);
    if (r == nullptr || s == nullptr || ECDSA_SIG_set0(sig, r, s) != SIGNATURE_TYPE_ES256) {
        BN_free(r);
        BN_free(s);
        ECDSA_SIG_free(sig);
        throw std::runtime_error("failed to construct ECDSA signature");
    }
    const int derLength = i2d_ECDSA_SIG(sig, nullptr);
    if (derLength <= 0) {
        ECDSA_SIG_free(sig);
        throw std::runtime_error("failed to encode ECDSA signature");
    }
    std::vector<Byte> encoded(static_cast<size_t>(derLength));
    Byte* writePos = encoded.data();
    i2d_ECDSA_SIG(sig, &writePos);
    ECDSA_SIG_free(sig);
    return encoded;
}

bool VerifyEs256(EVP_MD_CTX* ctx, EVP_PKEY* key, const std::string& signingInput,
    const std::vector<Byte>& signature, std::string& errorInfo)
{
    if (EVP_PKEY_base_id(key) != EVP_PKEY_EC) {
        errorInfo = "ES256 requires an EC public key";
        return false;
    }
    std::vector<Byte> der;
    try {
        der = EcdsaRawToDer(signature);
    } catch (const std::exception& e) {
        errorInfo = e.what();
        return false;
    }
    const Byte* message = static_cast<const Byte*>(
        static_cast<const void*>(signingInput.data()));
    if (EVP_DigestVerifyInit(ctx, nullptr, EVP_sha256(), nullptr, key) != 1 ||
        EVP_DigestVerify(ctx, der.data(), der.size(), message, signingInput.size()) != 1) {
        errorInfo = "ES256 signature verification failed";
        return false;
    }
    return true;
}

bool VerifyEdDsa(EVP_MD_CTX* ctx, EVP_PKEY* key, const std::string& signingInput,
    const std::vector<Byte>& signature, std::string& errorInfo)
{
    if (EVP_PKEY_base_id(key) != EVP_PKEY_ED25519) {
        errorInfo = "EdDSA requires an Ed25519 public key";
        return false;
    }
    const Byte* message = static_cast<const Byte*>(
        static_cast<const void*>(signingInput.data()));
    if (EVP_DigestVerifyInit(ctx, nullptr, nullptr, nullptr, key) != 1 ||
        EVP_DigestVerify(ctx, signature.data(), signature.size(), message, signingInput.size()) != 1) {
        errorInfo = "EdDSA signature verification failed";
        return false;
    }
    return true;
}

bool VerifyWithKey(EVP_PKEY* key, const std::string& alg, const std::string& signingInput,
    const std::vector<Byte>& signature, std::string& errorInfo)
{
    EVP_MD_CTX* ctx = EVP_MD_CTX_new();
    if (ctx == nullptr) {
        errorInfo = "failed to allocate verification context";
        return false;
    }
    bool valid = false;
    if (alg == "ES256") {
        valid = VerifyEs256(ctx, key, signingInput, signature, errorInfo);
    } else if (alg == "EdDSA") {
        valid = VerifyEdDsa(ctx, key, signingInput, signature, errorInfo);
    } else {
        errorInfo = "unsupported signature algorithm: " + alg;
    }
    EVP_MD_CTX_free(ctx);
    return valid;
}

bool VerifySingleSignature(const AgentCard& card, const AgentCardSignature& sig,
    const AgentCardSignatureConfig& config, const std::string& payloadBase64, std::string& errorInfo)
{
    (void)card;
    const std::vector<Byte> protectedBytes = Base64UrlDecode(sig.protected_);
    const std::string protectedJson(protectedBytes.begin(), protectedBytes.end());
    const nlohmann::json header = nlohmann::json::parse(protectedJson);
    if (!header.is_object() || !header.contains("alg") || !header.at("alg").is_string() ||
        !header.contains("kid") || !header.at("kid").is_string()) {
        errorInfo = "protected header missing alg/kid";
        return false;
    }
    const std::string alg = header.at("alg").get<std::string>();
    const std::string kid = header.at("kid").get<std::string>();
    if (alg != "ES256" && alg != "EdDSA") {
        errorInfo = "unsupported signature algorithm: " + alg;
        return false;
    }
    const auto keyIt = config.trustedKeys.find(kid);
    if (keyIt == config.trustedKeys.end()) {
        errorInfo = "unknown trusted key id: " + kid;
        return false;
    }
    std::string keyError;
    auto key = LoadPublicKey(keyIt->second, keyError);
    if (!key || !keyError.empty()) {
        errorInfo = keyError.empty() ? "invalid trusted public key" : keyError;
        return false;
    }
    const std::vector<Byte> signature = Base64UrlDecode(sig.signature);
    const std::string signingInput = sig.protected_ + "." + payloadBase64;
    return VerifyWithKey(key.get(), alg, signingInput, signature, errorInfo);
}

} // namespace

std::string CanonicalizeAgentCardPayload(const AgentCard& card)
{
    nlohmann::json payload;
    bool usedRawDocument = false;
    if (card.rawDocument.has_value() && !card.rawDocument->empty()) {
        nlohmann::json parsed = nlohmann::json::parse(*card.rawDocument, nullptr, false);
        if (!parsed.is_discarded() && parsed.is_object()) {
            payload = std::move(parsed);
            usedRawDocument = true;
        }
    }
    if (!usedRawDocument) {
        payload = card;
    }
    if (payload.is_object()) {
        payload.erase("signatures");
    }
    std::string canonical;
    AppendCanonicalJson(canonical, payload);
    return canonical;
}

bool VerifyAgentCardSignatures(const AgentCard& card, const AgentCardSignatureConfig& config,
    std::string& errorInfo)
{
    if (!config.requireSignature) {
        return true;
    }
    if (!card.signatures.has_value() || card.signatures->empty()) {
        errorInfo = "agent card signature missing";
        return false;
    }
    if (config.trustedKeys.empty()) {
        errorInfo = "agent card signature verification requires trusted keys";
        return false;
    }
    const std::string payload = CanonicalizeAgentCardPayload(card);
    const std::string payloadBase64 = Base64UrlEncode(payload);
    std::string lastError;
    for (const AgentCardSignature& sig : *card.signatures) {
        try {
            std::string verifyError;
            if (VerifySingleSignature(card, sig, config, payloadBase64, verifyError)) {
                return true;
            }
            lastError = verifyError;
        } catch (const std::exception& e) {
            lastError = e.what();
        }
    }
    errorInfo = lastError.empty() ? "agent card signature verification failed" : lastError;
    return false;
}

} // namespace A2A::Client
