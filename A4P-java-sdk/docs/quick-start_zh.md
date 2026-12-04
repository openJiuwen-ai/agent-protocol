# A4P Java SDK 快速开始

> 目标：构建并测试 A4P Java SDK，然后运行 `PaymentExample` 走完支付意图的完整生命周期——创建（L1）→ 签发（L2）→ 用户授权（L3）→ 激活 → 支付预留 → 完成。
>
> English: [quick-start.md](quick-start.md)

## 1. 前置条件

| 依赖 | 要求 |
| --- | --- |
| JDK | ≥ 17 |
| Maven | ≥ 3.9 |
| 网络 | 首次运行示例需从 Maven Central 拉取 exec 插件 |

版本说明：SDK 构件版本 `0.3.0`，实现的支付意图协议报文版本为 `1.0`。

## 2. 构建与测试

```bash
cd A4P-java-sdk
mvn test
mvn package
```

也可用脚本（需 Bash；在 `A4P-java-sdk` 目录内执行）：

```bash
bash scripts/build.sh build   # 打包（跳过测试）
bash scripts/build.sh ut      # SDK + 示例测试（JaCoCo 覆盖率报告输出到 outputs/）
```

## 3. 运行 PaymentExample

在**仓库根目录**（`agent-protocol`）执行：

```bash
mvn -f A4P-java-sdk/pom.xml install
mvn -f A4P-java-sdk/examples/pom.xml compile org.codehaus.mojo:exec-maven-plugin:3.6.3:java "-Dexec.mainClass=io.openjiuwen.a4p.examples.PaymentExample"
```

示例使用相互独立的智能体 / 意图中心 / 用户三组 RSA-3072 密钥对，依次演示：

1. `createIntent`：智能体创建并签署 L1；
2. `issueIntent`：意图中心验证 L1、绑定身份并签署 L2；
3. `signIntent`：用户验证 L2 后签署 L3；
4. `activateIntent`：激活意图，冻结授权快照；
5. `verifyIntentAuthenticity`：校验签名链真实性；
6. `createExecution` / `completeExecution`：支付预留与完成，打印剩余额度；
7. 经 `A4pIntentCodec` 对执行上下文做序列化 / 反序列化往返。

## 4. 预期结果

构建输出 `BUILD SUCCESS`；示例依次打印各阶段结果与剩余金额。测试夹具中的摘要签名器仅为确定性测试替身，**不得**用于真实授权。

## 5. 安全边界（使用前必读）

- **执行账本在内存中**：SDK 不持久化上下文。应用需自行实现持久化、数据库加锁、防重放与密钥-身份绑定；跨进程 / 多副本不共享 `synchronized` 同步。
- **上下文 JSON 仅用于本地持久化**，不能当网络报文使用；恢复时不会重新验证签名，完整性保护由调用方负责。
- **SDK 不内置签名实现**：通过 `Signer` / `SignatureVerifier` 接口注入；推荐 `Rsa3072` 适配器。
- 幂等键：`intentId`（一个意图一份上下文）、`orderId`（支付幂等）。应用完成真实支付后须调用 `completeExecution` 或 `cancelExecution`。

## 进阶阅读

- SDK 指南：[A4P-java-sdk/README_zh.md](../README_zh.md)
- API 参考：[docs/API_zh.md](API_zh.md)
- 规范化 JSON 与签名字节规则（与 ArkTS 共享）：[docs/serialization_and_signature_rules_zh.md](serialization_and_signature_rules_zh.md)
- HarmonyOS 端实现：[A4P ArkTS 快速开始](../../A4P-arkts-sdk/docs/quick-start_zh.md)

---

## 返回导航

- [返回文档首页](../../docs/README.md)
- [构建与测试指南](../../docs/zh/how-to/build-and-test.md)
- [生态架构说明](../../docs/zh/explanation/architecture.md)
