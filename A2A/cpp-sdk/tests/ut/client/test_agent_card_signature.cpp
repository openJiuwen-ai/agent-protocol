/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#include <gtest/gtest.h>

#include <openssl/bio.h>
#include <openssl/bn.h>
#include <openssl/ecdsa.h>
#include <openssl/evp.h>
#include <openssl/pem.h>
#include <openssl/ec.h>
#include <openssl/obj_mac.h>

#include <memory>
#include <string>
#include <vector>

#include <nlohmann/json.hpp>

#include "client/agent_card_signature.h"
#include "client/http_card_resolver_builder.h"
#include "error.h"
#include "jsonrpc.h"
#include "signed_card_http_stub.h"
#include "types.h"

namespace A2A::Client {
namespace {

constexpr size_t B64_GROUP_BYTES = 3;
constexpr uint32_t B64_MASK = 63;
constexpr int B64_SHIFT_18 = 18;
constexpr int B64_SHIFT_12 = 12;
constexpr int B64_SHIFT_6 = 6;
constexpr int BYTE_BITS = 8;
constexpr size_t ES256_SIGNATURE_BYTES = 64;
constexpr size_t ES256_COORDINATE_BYTES = 32;

std::string B64Url(const std::vector<unsigned char>& data)
{
    static constexpr char kAlphabet[] =
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
    std::string out;
    size_t i = 0;
    while (i + B64_GROUP_BYTES <= data.size()) {
        const uint32_t v = (static_cast<uint32_t>(data[i]) << 16) |
            (static_cast<uint32_t>(data[i + 1]) << BYTE_BITS) | data[i + 2];
        out.push_back(kAlphabet[(v >> B64_SHIFT_18) & B64_MASK]);
        out.push_back(kAlphabet[(v >> B64_SHIFT_12) & B64_MASK]);
        out.push_back(kAlphabet[(v >> B64_SHIFT_6) & B64_MASK]);
        out.push_back(kAlphabet[v & B64_MASK]);
        i += B64_GROUP_BYTES;
    }
    if (i < data.size()) {
        uint32_t v = static_cast<uint32_t>(data[i]) << 16;
        if (i + 1 < data.size()) {
            v |= static_cast<uint32_t>(data[i + 1]) << BYTE_BITS;
        }
        out.push_back(kAlphabet[(v >> B64_SHIFT_18) & B64_MASK]);
        out.push_back(kAlphabet[(v >> B64_SHIFT_12) & B64_MASK]);
        if (i + 1 < data.size()) {
            out.push_back(kAlphabet[(v >> B64_SHIFT_6) & B64_MASK]);
        }
    }
    return out;
}

std::string B64Url(const std::string& text)
{
    return B64Url(std::vector<unsigned char>(text.begin(), text.end()));
}

struct KeyMaterial {
    std::shared_ptr<EVP_PKEY> pkey;
    std::string publicPem;
};

KeyMaterial GenerateEcKey()
{
    std::unique_ptr<EVP_PKEY_CTX, decltype(&EVP_PKEY_CTX_free)> ctx(
        EVP_PKEY_CTX_new_id(EVP_PKEY_EC, nullptr), EVP_PKEY_CTX_free);
    EXPECT_NE(ctx, nullptr);
    EXPECT_EQ(EVP_PKEY_keygen_init(ctx.get()), 1);
    EXPECT_EQ(EVP_PKEY_CTX_set_ec_paramgen_curve_nid(ctx.get(), NID_X9_62_prime256v1), 1);
    EVP_PKEY* raw = nullptr;
    EXPECT_EQ(EVP_PKEY_keygen(ctx.get(), &raw), 1);
    KeyMaterial result;
    result.pkey = std::shared_ptr<EVP_PKEY>(raw, EVP_PKEY_free);
    BIO* bio = BIO_new(BIO_s_mem());
    PEM_write_bio_PUBKEY(bio, raw);
    BUF_MEM* mem = nullptr;
    BIO_get_mem_ptr(bio, &mem);
    result.publicPem.assign(mem->data, mem->length);
    BIO_free(bio);
    return result;
}

KeyMaterial GenerateEd25519Key()
{
    std::unique_ptr<EVP_PKEY_CTX, decltype(&EVP_PKEY_CTX_free)> ctx(
        EVP_PKEY_CTX_new_id(EVP_PKEY_ED25519, nullptr), EVP_PKEY_CTX_free);
    EXPECT_NE(ctx, nullptr);
    EXPECT_EQ(EVP_PKEY_keygen_init(ctx.get()), 1);
    EVP_PKEY* raw = nullptr;
    EXPECT_EQ(EVP_PKEY_keygen(ctx.get(), &raw), 1);
    KeyMaterial result;
    result.pkey = std::shared_ptr<EVP_PKEY>(raw, EVP_PKEY_free);
    BIO* bio = BIO_new(BIO_s_mem());
    PEM_write_bio_PUBKEY(bio, raw);
    BUF_MEM* mem = nullptr;
    BIO_get_mem_ptr(bio, &mem);
    result.publicPem.assign(mem->data, mem->length);
    BIO_free(bio);
    return result;
}

using Byte = unsigned char;

std::string SignEs256(EVP_PKEY* key, const std::string& data)
{
    std::unique_ptr<EVP_MD_CTX, decltype(&EVP_MD_CTX_free)> md(EVP_MD_CTX_new(), EVP_MD_CTX_free);
    EXPECT_EQ(EVP_DigestSignInit(md.get(), nullptr, EVP_sha256(), nullptr, key), 1);
    size_t derLen = 0;
    EXPECT_EQ(EVP_DigestSign(md.get(), nullptr, &derLen,
        static_cast<const Byte*>(static_cast<const void*>(data.data())), data.size()), 1);
    std::vector<unsigned char> der(derLen);
    EXPECT_EQ(EVP_DigestSign(md.get(), der.data(), &derLen,
        static_cast<const Byte*>(static_cast<const void*>(data.data())), data.size()), 1);
    der.resize(derLen);
    const unsigned char* cursor = der.data();
    std::unique_ptr<ECDSA_SIG, decltype(&ECDSA_SIG_free)> sig(
        d2i_ECDSA_SIG(nullptr, &cursor, static_cast<long>(der.size())), ECDSA_SIG_free);
    EXPECT_NE(sig, nullptr);
    const BIGNUM* r = nullptr;
    const BIGNUM* s = nullptr;
    ECDSA_SIG_get0(sig.get(), &r, &s);
    std::vector<Byte> raw(ES256_SIGNATURE_BYTES, 0);
    EXPECT_EQ(BN_bn2binpad(r, raw.data(), ES256_COORDINATE_BYTES), ES256_COORDINATE_BYTES);
    EXPECT_EQ(BN_bn2binpad(s, raw.data() + ES256_COORDINATE_BYTES, ES256_COORDINATE_BYTES),
        ES256_COORDINATE_BYTES);
    return std::string(raw.begin(), raw.end());
}

std::string SignEd25519(EVP_PKEY* key, const std::string& data)
{
    std::unique_ptr<EVP_MD_CTX, decltype(&EVP_MD_CTX_free)> md(EVP_MD_CTX_new(), EVP_MD_CTX_free);
    EXPECT_EQ(EVP_DigestSignInit(md.get(), nullptr, nullptr, nullptr, key), 1);
    size_t sigLen = 0;
    EXPECT_EQ(EVP_DigestSign(md.get(), nullptr, &sigLen,
        static_cast<const Byte*>(static_cast<const void*>(data.data())), data.size()), 1);
    std::vector<unsigned char> sig(sigLen);
    EXPECT_EQ(EVP_DigestSign(md.get(), sig.data(), &sigLen,
        static_cast<const Byte*>(static_cast<const void*>(data.data())), data.size()), 1);
    sig.resize(sigLen);
    return std::string(sig.begin(), sig.end());
}

AgentCard MakeCard()
{
    AgentCard card;
    card.name = "Signed Agent";
    card.description = "signed card";
    card.version = "1.0.0";
    AgentCapabilities caps;
    caps.streaming = true;
    caps.pushNotifications = false;
    card.capabilities = caps;
    card.defaultInputModes = {"text/plain"};
    card.defaultOutputModes = {"text/plain"};
    AgentInterface iface;
    iface.url = "https://agent.example.com/jsonrpc";
    iface.protocolBinding = "JSONRPC";
    iface.protocolVersion = "1.0";
    card.supportedInterfaces.push_back(iface);
    return card;
}

AgentCardSignature MakeSignature(const std::string& kid, const std::string& alg,
    const std::string& protectedHeader, const std::string& signatureBytes)
{
    AgentCardSignature sig;
    sig.protected_ = B64Url(protectedHeader);
    sig.signature = B64Url(signatureBytes);
    (void)kid;
    (void)alg;
    return sig;
}

std::string SigningInput(AgentCard card, const std::string& protectedHeader)
{
    return B64Url(protectedHeader) + "." + B64Url(CanonicalizeAgentCardPayload(card));
}

TEST(AgentCardSignatureTest, VerifiesEs256AndEdDsaSignatures)
{
    AgentCard card = MakeCard();
    const KeyMaterial ec = GenerateEcKey();
    const std::string ecHeader = R"({"alg":"ES256","typ":"JOSE","kid":"ec-1"})";
    card.signatures = std::vector<AgentCardSignature>{
        MakeSignature("ec-1", "ES256", ecHeader, SignEs256(ec.pkey.get(), SigningInput(card, ecHeader)))
    };
    std::string error;
    AgentCardSignatureConfig config;
    config.requireSignature = true;
    config.trustedKeys["ec-1"] = ec.publicPem;
    EXPECT_TRUE(VerifyAgentCardSignatures(card, config, error)) << error;

    AgentCard edCard = MakeCard();
    const KeyMaterial ed = GenerateEd25519Key();
    const std::string edHeader = R"({"alg":"EdDSA","typ":"JOSE","kid":"ed-1"})";
    edCard.signatures = std::vector<AgentCardSignature>{
        MakeSignature("ed-1", "EdDSA", edHeader, SignEd25519(ed.pkey.get(), SigningInput(edCard, edHeader)))
    };
    AgentCardSignatureConfig edConfig;
    edConfig.requireSignature = true;
    edConfig.trustedKeys["ed-1"] = ed.publicPem;
    EXPECT_TRUE(VerifyAgentCardSignatures(edCard, edConfig, error)) << error;
}

TEST(AgentCardSignatureTest, RejectsTamperedUnknownKeyMissingAndUnsupportedAlg)
{
    AgentCard card = MakeCard();
    const KeyMaterial ec = GenerateEcKey();
    const std::string header = R"({"alg":"ES256","typ":"JOSE","kid":"ec-1"})";
    card.signatures = std::vector<AgentCardSignature>{
        MakeSignature("ec-1", "ES256", header, SignEs256(ec.pkey.get(), SigningInput(card, header)))
    };
    AgentCardSignatureConfig config;
    config.requireSignature = true;
    config.trustedKeys["ec-1"] = ec.publicPem;
    std::string error;

    AgentCard tampered = card;
    tampered.description = "tampered";
    EXPECT_FALSE(VerifyAgentCardSignatures(tampered, config, error));
    EXPECT_FALSE(error.empty());

    AgentCardSignatureConfig unknown = config;
    unknown.trustedKeys.clear();
    unknown.trustedKeys["other"] = ec.publicPem;
    EXPECT_FALSE(VerifyAgentCardSignatures(card, unknown, error));

    AgentCard unsignedCard = card;
    unsignedCard.signatures.reset();
    EXPECT_FALSE(VerifyAgentCardSignatures(unsignedCard, config, error));
    EXPECT_NE(error.find("missing"), std::string::npos);

    AgentCard badAlg = card;
    const std::string badHeader = R"({"alg":"RS256","typ":"JOSE","kid":"ec-1"})";
    (*badAlg.signatures)[0] = MakeSignature("ec-1", "RS256", badHeader, "sig");
    EXPECT_FALSE(VerifyAgentCardSignatures(badAlg, config, error));
    EXPECT_NE(error.find("unsupported"), std::string::npos);

    AgentCardSignatureConfig disabled;
    EXPECT_TRUE(VerifyAgentCardSignatures(tampered, disabled, error));
}

TEST(AgentCardSignatureTest, AcceptsOneValidSignatureAmongMultiple)
{
    AgentCard card = MakeCard();
    const KeyMaterial ec = GenerateEcKey();
    const std::string header = R"({"alg":"ES256","typ":"JOSE","kid":"ec-1"})";
    const std::string valid = SignEs256(ec.pkey.get(), SigningInput(card, header));
    card.signatures = std::vector<AgentCardSignature>{
        MakeSignature("ec-1", "ES256", header, "bad-signature"),
        MakeSignature("ec-1", "ES256", header, valid)
    };
    AgentCardSignatureConfig config;
    config.requireSignature = true;
    config.trustedKeys["ec-1"] = ec.publicPem;
    std::string error;
    EXPECT_TRUE(VerifyAgentCardSignatures(card, config, error)) << error;
}

TEST(AgentCardSignatureTest, BuilderRejectsEnabledVerificationWithoutTrustedKeys)
{
    AgentCardSignatureConfig config;
    config.requireSignature = true;
    auto resolver = HttpCardResolverBuilder::Build(
        "https://example.com", "/.well-known/agent-card.json", {}, CardCacheConfig{}, config);
    EXPECT_EQ(resolver, nullptr);
}

constexpr const char* RAW_SIGNED_CARD_HEADER = R"({"alg":"ES256","typ":"JOSE","kid":"ec-1"})";

constexpr const char* RAW_SIGNED_CARD_DOCUMENT = R"JSON({
  "version": "1.0.0",
  "name": "Raw Signed Agent",
  "description": "raw signed card",
  "capabilities": {"xCapability": "retained", "streaming": true},
  "defaultInputModes": ["text/plain"],
  "defaultOutputModes": ["text/plain"],
  "skills": [],
  "supportedInterfaces": [
    {"url": "https://agent.example.com/jsonrpc", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}
  ],
  "x-extension": {"foo": "bar"}
})JSON";

std::string RawSignedCardCanonicalPayload()
{
    return R"JSON({"capabilities":{"streaming":true,"xCapability":"retained"},)JSON"
        R"JSON("defaultInputModes":["text/plain"],"defaultOutputModes":["text/plain"],)JSON"
        R"JSON("description":"raw signed card","name":"Raw Signed Agent","skills":[],)JSON"
        R"JSON("supportedInterfaces":[{"protocolBinding":"JSONRPC","protocolVersion":"1.0",)JSON"
        R"JSON("url":"https://agent.example.com/jsonrpc"}],"version":"1.0.0",)JSON"
        R"JSON("x-extension":{"foo":"bar"}})JSON";
}

std::string BuildSignedRawCardDocument(const KeyMaterial& ec, const std::string& header)
{
    nlohmann::json document = nlohmann::json::parse(RAW_SIGNED_CARD_DOCUMENT);
    const std::string payload = RawSignedCardCanonicalPayload();
    const std::string signature = SignEs256(ec.pkey.get(), B64Url(header) + "." + B64Url(payload));
    document["signatures"] = nlohmann::json::array({
        {{"protected", B64Url(header)}, {"signature", B64Url(signature)}}
    });
    return document.dump();
}

TEST(AgentCardSignatureTest, VerifiesAgainstRawResponseDocumentIncludingUnknownFields)
{
    const KeyMaterial ec = GenerateEcKey();
    const std::string header = RAW_SIGNED_CARD_HEADER;
    nlohmann::json document = nlohmann::json::parse(RAW_SIGNED_CARD_DOCUMENT);
    const std::string signature = SignEs256(
        ec.pkey.get(), B64Url(header) + "." + B64Url(RawSignedCardCanonicalPayload()));
    document["signatures"] = nlohmann::json::array({
        {{"protected", B64Url(header)}, {"signature", B64Url(signature)}}
    });

    AgentCard card = nlohmann::json::parse(document.dump()).get<AgentCard>();
    ASSERT_TRUE(card.rawDocument.has_value());
    EXPECT_EQ(CanonicalizeAgentCardPayload(card), RawSignedCardCanonicalPayload());

    AgentCardSignatureConfig config;
    config.requireSignature = true;
    config.trustedKeys["ec-1"] = ec.publicPem;
    std::string error;
    EXPECT_TRUE(VerifyAgentCardSignatures(card, config, error)) << error;

    nlohmann::json tamperedDocument = document;
    tamperedDocument["x-extension"]["foo"] = "tampered";
    AgentCard tamperedCard = nlohmann::json::parse(tamperedDocument.dump()).get<AgentCard>();
    EXPECT_FALSE(VerifyAgentCardSignatures(tamperedCard, config, error));

    nlohmann::json strippedDocument = document;
    strippedDocument.erase("x-extension");
    AgentCard strippedCard = nlohmann::json::parse(strippedDocument.dump()).get<AgentCard>();
    EXPECT_FALSE(VerifyAgentCardSignatures(strippedCard, config, error));
}

AgentCardSignatureConfig RawCardSignatureConfig(const KeyMaterial& ec)
{
    AgentCardSignatureConfig config;
    config.requireSignature = true;
    config.trustedKeys["ec-1"] = ec.publicPem;
    return config;
}

constexpr int CARD_FETCH_TIMEOUT_SECONDS = 5;
constexpr int SIGNED_CARD_CACHE_TTL_SECONDS = 60;
constexpr uint32_t SIGNED_CARD_CACHE_MAX_ENTRIES = 8;

CardCacheConfig EnabledSignedCardCache()
{
    CardCacheConfig config;
    config.enabled = true;
    config.ttl = SIGNED_CARD_CACHE_TTL_SECONDS;
    config.maxEntries = SIGNED_CARD_CACHE_MAX_ENTRIES;
    return config;
}

TEST(AgentCardSignatureTest, ResolverVerifiesSignedCardAndCachesIt)
{
    const KeyMaterial ec = GenerateEcKey();
    SignedCardHttpStub stub;
    ASSERT_TRUE(stub.Start());
    stub.SetBody(BuildSignedRawCardDocument(ec, RAW_SIGNED_CARD_HEADER));

    auto resolver = HttpCardResolverBuilder::Build(stub.BaseUrl(), "/.well-known/agent-card.json", {},
        EnabledSignedCardCache(), RawCardSignatureConfig(ec));
    ASSERT_NE(resolver, nullptr);

    AgentCard first = resolver->GetAgentCard(std::nullopt, CARD_FETCH_TIMEOUT_SECONDS).get();
    EXPECT_EQ(first.name, "Raw Signed Agent");
    ASSERT_TRUE(first.rawDocument.has_value());
    EXPECT_NE(first.rawDocument->find("x-extension"), std::string::npos);
    EXPECT_EQ(stub.RequestCount(), 1u);

    AgentCard second = resolver->GetAgentCard(std::nullopt, CARD_FETCH_TIMEOUT_SECONDS).get();
    EXPECT_EQ(second.name, "Raw Signed Agent");
    EXPECT_EQ(stub.RequestCount(), 1u);
}

TEST(AgentCardSignatureTest, ResolverRejectsTamperedCardWithoutCaching)
{
    const KeyMaterial ec = GenerateEcKey();
    nlohmann::json tampered = nlohmann::json::parse(BuildSignedRawCardDocument(ec, RAW_SIGNED_CARD_HEADER));
    tampered["description"] = "tampered after signing";

    SignedCardHttpStub stub;
    ASSERT_TRUE(stub.Start());
    stub.SetBody(tampered.dump());

    auto resolver = HttpCardResolverBuilder::Build(stub.BaseUrl(), "/.well-known/agent-card.json", {},
        EnabledSignedCardCache(), RawCardSignatureConfig(ec));
    ASSERT_NE(resolver, nullptr);

    for (size_t attempt = 1; attempt <= 2; ++attempt) {
        auto future = resolver->GetAgentCard(std::nullopt, CARD_FETCH_TIMEOUT_SECONDS);
        try {
            (void)future.get();
            FAIL() << "tampered card must not be accepted";
        } catch (const A2AClientException& e) {
            EXPECT_EQ(e.errorCode, static_cast<int>(A2AErrorCode::A2A_INVALID_FORMAT));
            EXPECT_NE(std::string(e.what()).find("signature verification failed"), std::string::npos);
        } catch (const std::exception& e) {
            FAIL() << "unexpected exception type: " << e.what();
        }
        EXPECT_EQ(stub.RequestCount(), attempt);
    }
}

} // namespace
} // namespace A2A::Client
