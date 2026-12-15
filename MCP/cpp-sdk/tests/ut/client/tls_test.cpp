/*
 * Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
 */

#include <chrono>
#include <csignal>
#include <cstdlib>
#include <functional>
#include <iostream>
#include <memory>
#include <string>
#include <thread>
#include <cstdio>

#include <arpa/inet.h>
#include <netinet/in.h>
#include <sys/socket.h>
#include <unistd.h>

#include <openssl/err.h>
#include <openssl/ssl.h>

#include <nlohmann/json.hpp>
#include "gtest/gtest.h"
#include "mcp_client.h"
#include "mcp_log.h"
#include "mcp_server.h"
#include "mcp_type.h"

const char* const ECHO_TOOL_NAME = "echo";
const char* const ECHO_TOOL_TITLE = "Echo Tool";
const char* const ECHO_TOOL_DESCRIPTION = "Echoes back the input message";
static constexpr int TEST_TIMEOUT_MS = 5000;
static constexpr int TEST_WAIT_TIME_MS = 500;

const char* const CA_CERT_PEM = R"(-----BEGIN CERTIFICATE-----
MIIDDTCCAfWgAwIBAgIUdO3ca9iu6Ho9+nPg8v3vVH63kWQwDQYJKoZIhvcNAQEL
BQAwFjEUMBIGA1UEAwwLTUNQLVRlc3QtQ0EwHhcNMjYxMjE1MDY1NjMwWhcNMzYx
MjEyMDY1NjMwWjAWMRQwEgYDVQQDDAtNQ1AtVGVzdC1DQTCCASIwDQYJKoZIhvcN
AQEBBQADggEPADCCAQoCggEBAMn98wBMtFjk3xQnl7BGxxy3IjJCjIr7+3m+ztmX
Tj8DReEkiAbCsl+hhC2+b1tXT2Btf941baRNHTB5/FzwhM+HooRjc9asMlHyseoy
12kIMnYU7cHxW6AcQvw0fFfAqjEwqcbpz8eW03tQ0VB4RnSNWXv3oJTaaNvFyxJp
eiTHGdFCC+AnRsDtwXmQ33YoRGtGxQeYejZPV1BjVzo0d+yk+4wiHvEeqXi/GlpY
Qd787gKM/AhqqGsNctx6v+U5sP6AddNEVRq0Ne6b46BJqdPBpzh3PBjv5vQuDDrB
naN69R5b1ZzZk+ilMTeN6uzPGuN+RK7KYKCdPW3pt4nZGEMCAwEAAaNTMFEwHQYD
VR0OBBYEFE7Pj/t731dHF51lf8Vg0b3kf2wrMB8GA1UdIwQYMBaAFE7Pj/t731dH
F51lf8Vg0b3kf2wrMA8GA1UdEwEB/wQFMAMBAf8wDQYJKoZIhvcNAQELBQADggEB
ABwCnFcQH5RYjpCGu+3W5iVwwvt8JSJddSBvf1XBge6UNCFwsWr91IK6rLIcFd9x
v5qmqg40h3pW+hwZ2ItcY+0ghG/CviAWrcbK3UUG5ECCbmwRLhhocahYTVpPYW3g
Yip6wGYuM1asrrpnHHITucU/9mphrEYsD82wfZmGHug2DVy5OoN8HEJxVk6BE02u
jOifiqETGbAy4657Gbty0m+K+KWzvLNRU2unuG0zml3s/AkeNJ7K1AOX9X5lxVAJ
pL9uoEPIG+GHTmTXiv6eqYI0YdpQjjfmX2Hh3vm+py+spriWoJndNIu7wtIi4CjJ
1zLPiUm3KU+iVlsex4//Q3k=
-----END CERTIFICATE-----)";

const char* const SERVER_CERT_PEM = R"(-----BEGIN CERTIFICATE-----
MIIDKDCCAhCgAwIBAgIUMQPgj/+hD+kDm4F2N0ubQcfp7ycwDQYJKoZIhvcNAQEL
BQAwFjEUMBIGA1UEAwwLTUNQLVRlc3QtQ0EwHhcNMjYxMjE1MDY1NzA5WhcNMzYx
MjEyMDY1NzA5WjARMQ8wDQYDVQQDDAZzZXJ2ZXIwggEiMA0GCSqGSIb3DQEBAQUA
A4IBDwAwggEKAoIBAQDF46pVPH8OLcrIiwHp7kjl3endcEI85+eIxHB4e/UR0FvR
UqQh6VHW8oMjAkUFOYGR3Aij9K3K+IdVcgtIAcIkMmLRrh+xreYxkgsS177R4CGC
N2a7BWNb7YB2vz8c2FQlrlFiFofyH+z/NUhiiYRo6ruY7rFp9UQpTgtBCK613cov
PoVqyFIhorYkyWUvFgyPercYDgjUmrLuYN2YZ4P7eAqnHW89TOrDOHp/34pL4t+E
XczOlYW1hDW+mIbMw3uXHFyt875PI20yN8e0dHiWVaZnKWCUQfcGTfmebg81fdh1
DecH/GUfrZKyRc+NMhYrA/sj/z7P94+GcMXhsnILAgMBAAGjczBxMBoGA1UdEQQT
MBGHBH8AAAGCCWxvY2FsaG9zdDATBgNVHSUEDDAKBggrBgEFBQcDATAdBgNVHQ4E
FgQUcMklllKXqEsJDOuhh8nxEnNZiEowHwYDVR0jBBgwFoAUTs+P+3vfV0cXnWV/
xWDRveR/bCswDQYJKoZIhvcNAQELBQADggEBAKl2kOvncCEeo+dcNnXROOVZFz1h
AmgmMQo7cvtWIpfUaILvrR2CMeGENSgKgOmL7FCHR3jo3EaHlEi7ord1uPJcF6qQ
2EOe1ZincrUG4AIth83o7AJ1lPf/s5Fqn7ro5Px4x1SF35J23iDgXHceDwVLdRsV
KFSRchiJuFhckqPB1N8t8Q/CcOoFxXTHa6AMkyqtjOeHQc3fTsicivoJoGDLv7cx
TD55dLfa+M0RXjBk/h6KOVgmO2PHhbKFE//KtR1aBIZnC8UFBDqIs2Wm5b8KJmT/
esyyPFTQLMDnlSUiGD8E5yBFCm8TeHiRudef7u2UZ/7FEDf0jq9mPT47zg8=
-----END CERTIFICATE-----)";

const char* const SERVER_KEY_PEM = R"(-----BEGIN PRIVATE KEY-----
MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQDF46pVPH8OLcrI
iwHp7kjl3endcEI85+eIxHB4e/UR0FvRUqQh6VHW8oMjAkUFOYGR3Aij9K3K+IdV
cgtIAcIkMmLRrh+xreYxkgsS177R4CGCN2a7BWNb7YB2vz8c2FQlrlFiFofyH+z/
NUhiiYRo6ruY7rFp9UQpTgtBCK613covPoVqyFIhorYkyWUvFgyPercYDgjUmrLu
YN2YZ4P7eAqnHW89TOrDOHp/34pL4t+EXczOlYW1hDW+mIbMw3uXHFyt875PI20y
N8e0dHiWVaZnKWCUQfcGTfmebg81fdh1DecH/GUfrZKyRc+NMhYrA/sj/z7P94+G
cMXhsnILAgMBAAECggEACHP+sTBp3wGuwV1KwiLnI0aU+FwUwERJvCpkAYmOAOpN
GcZ1c2tjjxKB7otoxl3b/o6PIe3QRLTUFx7Ng5Brqh8q4HkXKoBarnBmH7JumMmB
tO3H6iJDSch97dSijglhotBs8osy2HFrrsUoZ+km6lJonBJKKtQKytbmHSuRRvx0
ikiQ2l6trVYYvYGGiwEGfOZB709+0/b9wtBAz+jt1hbxtdbLOIu6ZjzFBeJXKO7h
y4Boib6muaF2Z9UfRxFPK7ityEsyzEz9r2u7KQdoMttXKHZekWNdakwNFMfE5nM4
xj6+aJvonT5yulogjLD613ddSsQqkLG/vYh6w0hV7QKBgQD9mVRSdHt4Q62kSceH
L8tt/GqoHaxMoAuZm17WP35A54WiLC5wKLKKXYY3tZEv47g0CkZHTvZvW4iXxHGJ
oXSZUaYYdRauE1jauE0KhzreqlgaDjr2kYGoyB+RMk/NpSTmeS0XRm/21ymSGISD
MA51W9dTE97uv8esgVtwkjkt3QKBgQDHw0668lHI5xOmrDV7vKrpYh4E3f6Yowp7
sOuor9ps6YlbMd5kyCjmAFwkR4GyCCVMqMGDkG4TWo9jhFKwhV+Ys3vj13n5dr8w
RcFaTQqrUWY0n8C8Dxo2xcBdduBsP6LboO8+67ircim/sWgmBPAYj7FdekwtDXXw
hyTCp5JlBwKBgH+URZF9vCfSlGaUH2bpKoRYeie9VdLuqSdLvLg4FQH994KQi4Qt
VTS6vC0GkNXwz9iOWrDBDsUS3XLMhvngWdJP+ylOrmxAm3DdSxTC12DxfYUOJ6en
p/0LQKZBE1i3fgrcZ0zQSL97mxQ+dVuyL3PnEjpfQsYFgSRNp3zIcy+ZAoGBAKcB
S2LTjzhMp4siUZxfAOwYkUw0Y9MsC2mZYYsnaY7AN4s8R9ct17Nh/aZ++ZjjYnuS
YiYhq0UW4uWqDI9zEZbSBvNWg6zhb7llt95MpmzPoojAPht67Ml5zfbVmY4mLXs8
MogB/eOnj+uo349ZdXizOO8TfXf01vL9qOfrvGIlAoGAQ4Q2jw77KTAp29p8OdAa
DnxMOuvOYEqI+e/UQSoyXeLk3yq11Gcbs5UgzOvuFNIXgT4YTgSUQbhD0+kj53Kb
iZ5k4w7uduhbEg73AXt1RFt6QJKWCxg0mpVre+BrTXsutUprkcRP081WoM5XWIya
bPoOXUIZcqG27u5wy6eICW0=
-----END PRIVATE KEY-----)";

const char* const CLIENT_CERT_PEM = R"(-----BEGIN CERTIFICATE-----
MIIDKDCCAhCgAwIBAgIUMQPgj/+hD+kDm4F2N0ubQcfp7ygwDQYJKoZIhvcNAQEL
BQAwFjEUMBIGA1UEAwwLTUNQLVRlc3QtQ0EwHhcNMjYxMjE1MDY1NzA5WhcNMzYx
MjEyMDY1NzA5WjARMQ8wDQYDVQQDDAZjbGllbnQwggEiMA0GCSqGSIb3DQEBAQUA
A4IBDwAwggEKAoIBAQCghKsb0KWsE4C89rkTfEwKcqZCFU5NI81jtMEe7W4af5GO
pKEn1onqpjJY7BL6O7aqk/v6FcIjcUV2vipd0r+DNIqzMdej7pJ1pCZCthNwcTOL
3eXUM17P8/yFfC+acwinuaJI+FTBL9EnmKvAGB5K8TpV+Cl4G2Vl01Luwto9Ll35
jlYPjcTP34jWx/nw6pMaY05Qy+Psx29ugqzy/wI5/aN28+GgAeD86D1PY51aN/qs
EaFOh8YuzTEDGku4CzVg7ZMYaxxA2B5QNWDtTmqdFzZaGjm2FwhVQIaW9ziO4X47
BOG6acQ8hewK/7LtIG/x51mYRuut2Hd18cBsfIlTAgMBAAGjczBxMBoGA1UdEQQT
MBGHBH8AAAGCCWxvY2FsaG9zdDATBgNVHSUEDDAKBggrBgEFBQcDAjAdBgNVHQ4E
FgQUNBvFGKMznVWk4yp/JjrXd/P7PSwwHwYDVR0jBBgwFoAUTs+P+3vfV0cXnWV/
xWDRveR/bCswDQYJKoZIhvcNAQELBQADggEBALh/X72a09LRMvvCT1KLnmYEUwYy
Briw/4EqIpRXWBq5N545MaDxIZsn0OXGqte1013GJVBU9lTYgnW0dWMTTnhnDjdq
iYwgpQ8Xs2yTXt+FnbWZwS24QBrlOCUxAP+IYZmQkZFn3S6HX6r04zwuvLBUJ1jF
Wmz8+KoQJmZfnZ/IBcPhjLZ+TaaH6nI26BV4TeKomIs6h1WLjKHudj7psAi9qXgc
kOsYgTQ3m5zzmflXod2PLc2JzMHjITjhVidXFAc7DyoGbx5MT2xvjYd5YkkqwRfJ
g9pLnguE9KVid3kIw1li8pvukcnWQC0niLPVRM/R4uVwxSkkF4ZPq14sIu4=
-----END CERTIFICATE-----)";

const char* const CLIENT_KEY_PEM = R"(-----BEGIN PRIVATE KEY-----
MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQCghKsb0KWsE4C8
9rkTfEwKcqZCFU5NI81jtMEe7W4af5GOpKEn1onqpjJY7BL6O7aqk/v6FcIjcUV2
vipd0r+DNIqzMdej7pJ1pCZCthNwcTOL3eXUM17P8/yFfC+acwinuaJI+FTBL9En
mKvAGB5K8TpV+Cl4G2Vl01Luwto9Ll35jlYPjcTP34jWx/nw6pMaY05Qy+Psx29u
gqzy/wI5/aN28+GgAeD86D1PY51aN/qsEaFOh8YuzTEDGku4CzVg7ZMYaxxA2B5Q
NWDtTmqdFzZaGjm2FwhVQIaW9ziO4X47BOG6acQ8hewK/7LtIG/x51mYRuut2Hd1
8cBsfIlTAgMBAAECggEAASr7RxBdZuNHcFiH391A0mH41V9BUBdewwce0UJJ/EsJ
pz+JuqKkIz8X+69QCLO5ha6I9U4GORV1u2zxHaNPExMlSojQza0Kh2ztKFbEd8Yj
FAqbxaT6tMmiKzh27N6XEAgDkcNYyS+3YQc1LLMgOUxdr8rGm8ybOsKZsQoIO3dh
bzgovbCA0+sjZhYqGFPhY4YoUGYfzQDxLXzJ+OETy8WD5XRWVtRWOeO4xVBcxDB8
fmxFcfgiXWAdCdjsJbwiotRzMHIOmG5oWLznWM2D8ZOzCVDbKvIZC3s36omNG237
YUXSVTmDicRNw92eFaaOtpSoaHNuNZzI+4/Tgz1KdQKBgQDfihQ2p+E1zCSq4+N9
RsSd6/zUpUayqLkn2ftOW8q2Bi3wD5PO98YvVBQebrm+/Rzq1PCGzMaeJHE6o5O9
nq1N274ScGRWmLzphed/Ly+YKgXBaxTDqG1uxPAWWlidg0Na++uPf89QnxlMqBSG
VcLP6SH2FY6EWVP997tRDSmp5QKBgQC309KMpqAzhPTExh52IwxAIGqtoIwncaY1
GIdNOxqF6HtSPuUPb5Z8TD7fau1K9rIBIACDsdoIAHBSBVn/S5eCP50xnONn44TS
SPY8dAQdS0M8X+mNbKLk3NtGlMYq2UhXAfdDK+vqYdOYlaB8WizXtKPt908XC1OR
YG3fRo3S1wKBgHtsSLbYwI8slP5J7zwnS74KI0Hhs4RHhlvLjmb4ZZdVGB4Y67p1
sdZF7QnUhvg91q6OPfOfsvZ0FpSS5qrmprd7YZnatnvdv0iMp4Hgsr2oTh86GW/i
WfG0CP++iHkHlbPxrmE/516TSau6jgKR7YtQJHEz+8l1bNun4aPhyaRFAoGAUfRr
8CzxS0bBYWD6f6zMb2KEbPggxA0VDqLq33G0N3MYV+iWcrVLIAtWFIE1XbByV7IO
yKfoDp0zdj3Qi9MFrxnxWQcbE1wKAT5qGTWYB/9f8HDKTTTbwrD8SZFWcBADAlds
B1Rzj0Eh9urua8JAL8LnOtaBOkLgdPXKxjpMTG0CgYEAzonHDZooNVENaSzxIIF0
9FCMzff93lOJ+Gm3kQV2R85/JQkkAMI2X5k80ghvQ8/x3PbyN6qOYknyBlOcP+gW
6Hf1HEvgHyu0ordO4l6vjSEzzWbaiRyceA886WqbF3VuA/InpS/XrA2D8Nsl+O6h
Xjz1fv1lqA/fkAghyFvE894=
-----END PRIVATE KEY-----)";


bool WriteStringToFile(const std::string& filename, const char* const str)
{
    if (!str) {
        std::cerr << "错误：传入的字符串为空指针" << std::endl;
        return false;
    }

    FILE* file = fopen(filename.c_str(), "w");
    if (!file) {
        std::cerr << "错误：无法创建或打开文件 " << filename << std::endl;
        return false;
    }

    int result = fprintf(file, "%s", str);
    fclose(file);

    if (result < 0) {
        std::cerr << "错误：写入文件时发生错误" << std::endl;
        return false;
    }

    return true;
}


namespace Mcp {
namespace Test {

class TlsTest : public ::testing::Test {
public:
    ~TlsTest() {}
protected:
    static constexpr uint16_t oneWayTlsPort = 8443;
    static constexpr uint16_t mutualTlsPort = 8444;

    static volatile sig_atomic_t gStop;

    static std::string host;

    // 用于异步服务器线程的变量
    std::unique_ptr<McpServer> server;
    std::thread serverThread;
    bool serverRunning = false;

    static void SignalHandler(int sig)
    {
        if (sig == SIGINT || sig == SIGTERM) {
            gStop = 1;
        }
    }

    void SetUp() override
    {
        // 初始化日志
        SetLogLevel(MCP_LOG_LEVEL_INFO);

        // 设置信号处理器
        std::signal(SIGINT, SignalHandler);
        std::signal(SIGTERM, SignalHandler);

        host = "127.0.0.1";
        gStop = 0;
    }

    void TearDown() override
    {
        StopServer();
        std::this_thread::sleep_for(std::chrono::milliseconds(TEST_WAIT_TIME_MS));
    }

    // 辅助函数：写入证书文件
    void WriteCertificateFiles()
    {
        WriteStringToFile("ca.cert.pem", CA_CERT_PEM);
        WriteStringToFile("server.cert.pem", SERVER_CERT_PEM);
        WriteStringToFile("server.key.pem", SERVER_KEY_PEM);
        WriteStringToFile("client.cert.pem", CLIENT_CERT_PEM);
        WriteStringToFile("client.key.pem", CLIENT_KEY_PEM);
    }

    // 辅助函数：创建服务器配置
    StreamableHttpServerConfig CreateHttpServerConfig(uint16_t port, bool mutualTls)
    {
        StreamableHttpServerConfig httpConfig;
        httpConfig.ioThreads = 1;
        httpConfig.isJsonResponseEnabled = true;
        httpConfig.endpoint = "https://" + host + ":" + std::to_string(port) + "/mcp";
        httpConfig.tlsConfig.enabled = true;

        httpConfig.tlsConfig.certFile = "./server.cert.pem";
        httpConfig.tlsConfig.keyFile = "./server.key.pem";

        if (mutualTls) {
            httpConfig.tlsConfig.caFile = "./ca.cert.pem";
            httpConfig.tlsConfig.verifyPeer = true;
        } else {
            httpConfig.tlsConfig.verifyPeer = false;
        }

        return httpConfig;
    }

    // 辅助函数：创建服务器基本配置
    ServerConfig CreateServerConfig()
    {
        ServerConfig serverConfig;
        serverConfig.name = "TlsDemoServer";
        serverConfig.version = "1.0.0";
        serverConfig.workerThreads = 1;
        return serverConfig;
    }

    // 辅助函数：创建echo工具的回调函数
    std::function<Mcp::CallToolResult(const Mcp::ServerContext&, const std::string&, const std::string&)>
    CreateEchoToolFunction()
    {
        return [](const Mcp::ServerContext & /* ctx */, const std::string &name, const std::string &arguments)
            -> Mcp::CallToolResult {
            Mcp::CallToolResult result;
            result.isError = false;
            try {
                std::string userQuery = "";
                // Parse string arguments to JSON for internal processing
                nlohmann::json argumentsJson = nlohmann::json::parse(arguments);
                if (argumentsJson.contains("user_query") && argumentsJson.at("user_query").is_string()) {
                    userQuery = argumentsJson.at("user_query").get<std::string>();
                }

                Mcp::TextContent textContent;
                textContent.text = "Echo: " + userQuery;
                result.content.push_back(textContent);

                nlohmann::json outputObj;
                outputObj["result"] = textContent.text;
                result.structuredContent = outputObj.dump();
            } catch (const std::exception &e) {
                result.isError = true;
                Mcp::TextContent errorContent;
                errorContent.text = std::string("Error: ") + e.what();
                result.content.push_back(errorContent);
            }
            return result;
        };
    }

    // 辅助函数：添加echo工具到服务器
    void AddEchoToolToServer()
    {
        auto echoFunc = CreateEchoToolFunction();
        std::string echoInputSchema = R"({"type": "object", "properties": {"user_query": {"type": "string",
            "description": "The user query."}}, "required": ["user_query"]})";
        std::string echoOutputSchema = R"({"type": "object", "properties": {"result": {"type": "string",
            "description": "The echoed message"}}})";
        std::string echoTitle = ECHO_TOOL_TITLE;
        std::string echoDescription = ECHO_TOOL_DESCRIPTION;

        try {
            Mcp::AddToolOptionalParams toolParams;
            toolParams.title = std::cref(echoTitle);
            toolParams.description = std::cref(echoDescription);
            toolParams.inputSchema = std::cref(echoInputSchema);
            toolParams.outputSchema = std::cref(echoOutputSchema);
            server->AddTool(ECHO_TOOL_NAME, echoFunc, toolParams);
            MCP_LOG(MCP_LOG_LEVEL_INFO, std::string("add tool success: ") + ECHO_TOOL_NAME);
        } catch (const std::exception &e) {
            MCP_LOG(MCP_LOG_LEVEL_ERROR, std::string("add tool failed: ") + e.what());
        } catch (...) {
            MCP_LOG(MCP_LOG_LEVEL_INFO, "add tool failed as expected");
        }
    }

    // 辅助函数：在独立线程中启动服务器
    void StartServerThread()
    {
        serverRunning = true;
        serverThread = std::thread([this]() {
            server->Run();
            serverRunning = false;
        });

        // 等待服务器启动
        std::this_thread::sleep_for(std::chrono::milliseconds(TEST_WAIT_TIME_MS));
    }

    // 辅助函数：等待服务器完全停止
    void WaitForServerShutdown(int maxWaitMs = TEST_TIMEOUT_MS)
    {
        auto start = std::chrono::steady_clock::now();
        while (serverRunning &&
               std::chrono::duration_cast<std::chrono::milliseconds>(
                   std::chrono::steady_clock::now() - start).count() < maxWaitMs) {
            std::this_thread::sleep_for(std::chrono::milliseconds(TEST_WAIT_TIME_MS));
        }
    }

    // 启动服务器的辅助函数 - 与server_example.cpp中的逻辑相同
    bool StartServer(uint16_t port, bool mutualTls = false)
    {
        try {
            // 步骤1: 写入证书文件
            WriteCertificateFiles();

            // 步骤2: 创建服务器配置
            ServerConfig serverConfig = CreateServerConfig();
            StreamableHttpServerConfig httpConfig = CreateHttpServerConfig(port, mutualTls);

            // 步骤3: 创建服务器实例
            server = McpServerFactory::CreateStreamableHttpServer(serverConfig, httpConfig);
            if (!server) {
                return false;
            }

            // 步骤4: 添加echo工具
            AddEchoToolToServer();

            // 步骤5: 在独立线程中启动服务器
            StartServerThread();

            // 步骤6: 检查服务器是否正在运行
            return server->IsRunning();
        } catch (const std::exception& e) {
            std::cerr << "Failed to start server: " << e.what() << std::endl;
            serverRunning = false;
            return false;
        }
    }

    // 停止服务器的辅助函数
    void StopServer()
    {
        if (server) {
            server->Stop();
            serverRunning = false;
        }

        if (serverThread.joinable()) {
            serverThread.join();
        }

        server.reset();
    }

    // 创建客户端并执行测试的辅助函数 - 与client_example.cpp中的逻辑相同
    bool TestClientConnection(uint16_t port, bool mutualTls = false)
    {
        try {
            ClientConfig clientConfig;
            clientConfig.name = "TlsDemoClient";
            clientConfig.version = "1.0.0";

            StreamableHttpClientConfig transportConfig;
            transportConfig.endpoint = "https://" + host + ":" + std::to_string(port) + "/mcp";
            transportConfig.tlsConfig.verifyPeer = true;

            transportConfig.tlsConfig.caFile = "./ca.cert.pem";
            if (mutualTls) {
                transportConfig.tlsConfig.certFile = "./client.cert.pem";
                transportConfig.tlsConfig.keyFile = "./client.key.pem";
            }

            auto client = McpClientFactory::CreateStreamableHttpClient(clientConfig, transportConfig);
            if (!client) {
                std::cerr << "Failed to create client" << std::endl;
                return false;
            }

            // 初始化握手
            auto initFuture = client->Initialize();
            auto initResult = initFuture.get();
            if (!initResult) {
                std::cerr << "Initialize returned null" << std::endl;
                return false;
            }
            std::cout << "Initialized. protocolVersion=" << initResult->protocolVersion << std::endl;

            // 调用echo工具，参数需满足 input schema 要求的 user_query
            nlohmann::json args = nlohmann::json::object();
            args["user_query"] = "hello tls";
            // Convert JSON to string for the interface
            auto callFuture = client->CallTool("echo", args.dump());
            auto callResult = callFuture.get();
            if (!callResult) {
                std::cerr << "CallTool returned null" << std::endl;
                return false;
            }

            std::cout << "CallTool done. isError=" << (callResult->isError ? "true" : "false") << std::endl;
            return !callResult->isError;
        } catch (const std::exception& e) {
            std::cerr << "Exception: " << e.what() << std::endl;
            return false;
        }
    }
};

// 静态成员初始化
volatile sig_atomic_t TlsTest::gStop = 0;
std::string TlsTest::host = "127.0.0.1";

// 测试用例：测试单向TLS连接 - 对应server_example.cpp中的单向TLS模式
TEST_F(TlsTest, TestOneWayTlsConnection)
{
    std::cout << "Testing one-way TLS connection..." << std::endl;
    std::cout << "Port: " << oneWayTlsPort << std::endl;

    // 启动单向TLS服务器
    ASSERT_TRUE(StartServer(oneWayTlsPort, false)) << "Failed to start one-way TLS server";

    // 等待服务器完全启动
    std::this_thread::sleep_for(std::chrono::milliseconds(TEST_WAIT_TIME_MS));

    // 创建客户端并测试连接
    bool success = TestClientConnection(oneWayTlsPort, false);

    // 停止服务器
    StopServer();
    WaitForServerShutdown();

    EXPECT_TRUE(success) << "One-way TLS client connection failed";
}

// 测试用例：测试双向TLS连接 - 对应server_example.cpp中的双向TLS模式
TEST_F(TlsTest, TestMutualTlsConnection)
{
    std::cout << "Testing mutual TLS connection..." << std::endl;
    std::cout << "Port: " << mutualTlsPort << std::endl;

    // 启动双向TLS服务器
    ASSERT_TRUE(StartServer(mutualTlsPort, true)) << "Failed to start mutual TLS server";

    // 等待服务器完全启动
    std::this_thread::sleep_for(std::chrono::milliseconds(TEST_WAIT_TIME_MS));

    // 创建客户端并测试连接
    bool success = TestClientConnection(mutualTlsPort, true);

    // 停止服务器
    StopServer();
    WaitForServerShutdown();

    EXPECT_TRUE(success) << "Mutual TLS client connection failed";
}

namespace {

// 保证断言提前返回时也不泄漏 fd / SSL 对象
struct FdGuard {
    int fd{-1};
    explicit FdGuard(int f) noexcept : fd(f) {}
    ~FdGuard()
    {
        if (fd >= 0) {
            ::close(fd);
        }
    }
    int Get() const noexcept { return fd; }
    FdGuard(const FdGuard&) = delete;
    FdGuard& operator=(const FdGuard&) = delete;
};

using SslCtxPtr = std::unique_ptr<SSL_CTX, decltype(&SSL_CTX_free)>;
using SslPtr = std::unique_ptr<SSL, decltype(&SSL_free)>;
using SslSessionPtr = std::unique_ptr<SSL_SESSION, decltype(&SSL_SESSION_free)>;

} // namespace

// 裸 TCP 连接辅助函数
static int ConnectTcp(const std::string& host, uint16_t port)
{
    int fd = ::socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) {
        return -1;
    }
    sockaddr_in addr{};
    addr.sin_family = AF_INET;
    addr.sin_port = htons(port);
    if (::inet_pton(AF_INET, host.c_str(), &addr.sin_addr) != 1 ||
        ::connect(fd, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) != 0) {
        ::close(fd);
        return -1;
    }
    return fd;
}

// 会话恢复用例：用裸 OpenSSL 客户端强制走 TLS 会话恢复路径。
// 服务端启用客户端证书校验时必须设置 session id context，否则恢复握手失败。
TEST_F(TlsTest, TestSessionResumption)
{
    ASSERT_TRUE(StartServer(mutualTlsPort, true)) << "Failed to start mutual TLS server";
    std::this_thread::sleep_for(std::chrono::milliseconds(TEST_WAIT_TIME_MS));

    SslCtxPtr ctx(SSL_CTX_new(TLS_client_method()), SSL_CTX_free);
    ASSERT_NE(ctx, nullptr);
    // 固定 TLS1.2，走确定性的会话恢复（避开 TLS1.3 post-handshake ticket 时序）
    SSL_CTX_set_min_proto_version(ctx.get(), TLS1_2_VERSION);
    SSL_CTX_set_max_proto_version(ctx.get(), TLS1_2_VERSION);
    ASSERT_EQ(SSL_CTX_load_verify_locations(ctx.get(), "./ca.cert.pem", nullptr), 1);
    ASSERT_EQ(SSL_CTX_use_certificate_file(ctx.get(), "./client.cert.pem", SSL_FILETYPE_PEM), 1);
    ASSERT_EQ(SSL_CTX_use_PrivateKey_file(ctx.get(), "./client.key.pem", SSL_FILETYPE_PEM), 1);
    SSL_CTX_set_verify(ctx.get(), SSL_VERIFY_PEER, nullptr);

    // 第一次握手，缓存会话
    SslSessionPtr session(nullptr, SSL_SESSION_free);
    {
        FdGuard fd(ConnectTcp(host, mutualTlsPort));
        ASSERT_GE(fd.Get(), 0) << "connect failed";
        SslPtr ssl(SSL_new(ctx.get()), SSL_free);
        ASSERT_NE(ssl, nullptr);
        SSL_set_fd(ssl.get(), fd.Get());
        ASSERT_EQ(SSL_connect(ssl.get()), 1) << "initial handshake failed";
        session.reset(SSL_get1_session(ssl.get()));
        SSL_shutdown(ssl.get());
    }
    ASSERT_NE(session, nullptr) << "no session captured";

    // 新建连接，用缓存会话尝试恢复
    FdGuard fd(ConnectTcp(host, mutualTlsPort));
    ASSERT_GE(fd.Get(), 0) << "connect failed";
    SslPtr ssl(SSL_new(ctx.get()), SSL_free);
    ASSERT_NE(ssl, nullptr);
    SSL_set_fd(ssl.get(), fd.Get());
    ASSERT_EQ(SSL_set_session(ssl.get(), session.get()), 1);

    int rc = SSL_connect(ssl.get());
    if (rc != 1) {
        char buf[256] = {0};
        ERR_error_string_n(ERR_get_error(), buf, sizeof(buf));
        ADD_FAILURE() << "resuming handshake failed: " << buf;
    } else {
        EXPECT_EQ(SSL_session_reused(ssl.get()), 1) << "handshake succeeded but session was not reused";
    }

    SSL_shutdown(ssl.get());
    StopServer();
    WaitForServerShutdown();
}

} // namespace Test
} // namespace Mcp
