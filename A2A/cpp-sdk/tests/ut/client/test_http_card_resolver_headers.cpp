/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
 */

#include <gtest/gtest.h>

#include <string>

#include "loopback_card_server.h"
#include "client/http_card_resolver_builder.h"

namespace A2A::Client {
namespace {

TEST(HttpCardResolverHeadersTest, DiscoveryRequestCarriesConfiguredHeaders)
{
    A2A::Client::Test::LoopbackCardServer server;
    ASSERT_TRUE(server.Start("Authorization: Bearer test-token\r\n"));

    auto resolver = HttpCardResolverBuilder::Build("http://127.0.0.1:" + std::to_string(server.Port()),
        "/.well-known/agent-card.json",
        {{"Authorization", "Bearer test-token"}, {"X-Tenant", "team-a"}});
    ASSERT_NE(resolver, nullptr);

    const AgentCard card = resolver->GetAgentCard(std::nullopt, 10).get();
    EXPECT_EQ(card.name, "Header Test Agent");
    EXPECT_TRUE(server.HeaderSeen());
}

TEST(HttpCardResolverHeadersTest, BuilderRejectsInvalidHeaderNameOrValue)
{
    auto badName = HttpCardResolverBuilder::Build("http://127.0.0.1:1", "/.well-known/agent-card.json",
        {{"Bad\r\nName", "value"}});
    EXPECT_EQ(badName, nullptr);

    auto badValue = HttpCardResolverBuilder::Build("http://127.0.0.1:1", "/.well-known/agent-card.json",
        {{"X-Test", "bad\r\nvalue"}});
    EXPECT_EQ(badValue, nullptr);

    auto badNul = HttpCardResolverBuilder::Build("http://127.0.0.1:1", "/.well-known/agent-card.json",
        {{"X-Test", std::string("bad\0value", 9)}});
    EXPECT_EQ(badNul, nullptr);
}

} // namespace
} // namespace A2A::Client
