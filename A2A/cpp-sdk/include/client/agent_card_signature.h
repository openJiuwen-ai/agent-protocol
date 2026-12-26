/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#ifndef A2A_AGENT_CARD_SIGNATURE
#define A2A_AGENT_CARD_SIGNATURE

#include <map>
#include <string>

#include "types.h"

namespace A2A::Client {

/**
 * @brief Optional Agent Card JWS verification configuration.
 */
struct AgentCardSignatureConfig {
    /** @brief Whether fetched Agent Cards must carry at least one valid signature. */
    bool requireSignature = false;
    /** @brief Trusted public keys keyed by JWS protected-header kid (PEM SPKI). */
    std::map<std::string, std::string> trustedKeys;
};

/**
 * @brief Canonicalize an Agent Card for A2A JWS verification.
 *
 * Uses the original JSON document preserved by the transport when available
 * (so unknown fields and omitted fields match what the issuer signed), and
 * otherwise serializes the struct. Removes the signatures field and applies
 * RFC 8785 (JCS) property ordering and string escaping rules.
 */
std::string CanonicalizeAgentCardPayload(const AgentCard& card);

/**
 * @brief Verify Agent Card JWS signatures against configured trusted keys.
 *
 * Returns true when verification is disabled, or when at least one signature
 * in the card verifies with a trusted key and supported algorithm (ES256 or
 * EdDSA). On failure returns false and fills errorInfo.
 */
bool VerifyAgentCardSignatures(const AgentCard& card, const AgentCardSignatureConfig& config,
    std::string& errorInfo);

} // namespace A2A::Client

#endif
