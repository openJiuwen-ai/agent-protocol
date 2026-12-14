# A4P ArkTS SDK 快速开始

> 目标：在命令行构建 `a4p` HAR 库与端侧测试 HAP，并了解在 DevEco Studio / 真机上运行 hypium 测试套件的路径。
>
> English: [quick-start.md](quick-start.md)

## 1. 前置条件

| 依赖 | 要求 |
| --- | --- |
| DevEco Studio | ≥ 5.0，含 HarmonyOS SDK API 12（`5.0.0(12)`） |
| ohpm / hvigorw | 命令行构建需要（在 PATH 中，或用 `--ohpm` / `--hvigorw` 显式指定） |
| Bash | 构建脚本需要（Windows 可用 Git Bash） |
| java | 打包端侧测试 HAP 需要（DevEco Studio 自带 JBR 可用） |

说明：本 SDK 是 HarmonyOS 上的 A4P 支付意图协议实现（HAR 模块名 `a4p`），协议报文版本 `1.0`，与 Java SDK 共用 L1/L2/L3 签名链、规范化 JSON 规则、错误码表与报文字段名。SDK 本身无三方运行时依赖。




## 2. 构建 HAR 与测试 HAP

```bash
cd A4P-arkts-sdk
bash scripts/build.sh
```

脚本依次执行：`ohpm install --all` → `hvigorw clean` → `hvigorw assembleHar`（release）→ `hvigorw genOnDeviceTestHap`（test 模式）。

产物：

| 产物 | 路径 |
| --- | --- |
| HAR 库 | `a4p/build/default/outputs/default/a4p.har` |
| 端侧测试 HAP（未签名） | `a4p/build/default/outputs/ohosTest/a4p-ohosTest-unsigned.hap` |

若 `ohpm` / `hvigorw` 不在 PATH：

```bash
bash scripts/build.sh --ohpm <path-to-ohpm> --hvigorw <path-to-hvigorw>
```

## 3. 运行测试

- **DevEco Studio**：打开工程后对 `a4p/src/ohosTest` 运行测试。
- **真机 / 模拟器**：HAP 需签名后才能安装——第 2 步命令行产物为未签名 HAP，不能直接安装；可在 DevEco Studio 中配置自动签名（File > Project Structure > Signing Configs），由 IDE 完成签名、安装与运行。

端侧套件共 300+ 用例，覆盖生命周期（create / issue / sign / activate / verify / revoke）、执行记账、配额上限与回滚、订单幂等、购物车模板匹配与编解码往返（`A4p.test.ets`、`A4pCodec.test.ets`、`Utils.test.ets` 等）。本地单测位于 `a4p/src/test`（需要 SDK Previewer）。

本 SDK 不附带示例应用：**测试源码即参考用法**（mock 位于 `a4p/src/ohosTest/`，为确定性测试替身，不得用于真实授权）。

## 4. 签名与验签接入

SDK 不内置任何签名实现，签名与验签完全通过接口由应用注入：

```typescript
// 接口由 SDK 定义，实现由应用提供
export interface Signer {
  sign(data: Uint8Array): SignatureInfo;
}
export interface SignatureVerifier {
  verify(data: Uint8Array, sig: SignatureInfo): VerificationResult;
}
```

关于签名算法：

- 协议规定的签名算法为 `RSA3072`；实现途径由应用自选，SDK 不使用、不依赖任何密码组件。
- 仓库内不含 ArkTS 侧的 `RSA3072` 参考实现：端侧测试使用确定性 `MockSigner`（XOR 测试替身，不得用于真实授权）；参考实现位于 Java 侧示例 [Rsa3072.java](../../A4P-java-sdk/examples/src/main/java/io/openjiuwen/a4p/examples/Rsa3072.java)。
- 互操作由**遵循同一规则**保证（规范化 JSON 与签名规则），与底层密码库无关：任意两端按 `RSA3072` 实现即可互操作，包括与 Java SDK 的 `Rsa3072` 适配器对接。

## 5. （可选）Docker 工具链

```bash
docker buildx build -f docker/Dockerfile --load -t a4p-arkts-builder .
docker run --rm -v "$PWD:/workspace" a4p-arkts-builder bash scripts/build.sh
```

镜像内置 JDK 17 与 HarmonyOS Command Line Tools（Linux x86_64），详见 [docker/README.md](../docker/README.md)。

## 已知边界

- 执行账本在内存中且按上下文独立：持久化、加锁持久化、防重放与密钥-身份绑定属于意图中心（应用）的职责。
- 上下文操作未加锁，仅在 ArkTS 单线程运行时内安全（Java SDK 的上下文方法为 `synchronized`，两者语义一致但覆盖范围都是单对象）。
- 所有生命周期 / 执行接口要求显式传入 `now`（epoch 毫秒）；SDK 不做时钟偏移容差，生产代码必须使用可信时钟。

## 进阶阅读

- SDK 指南：[A4P-arkts-sdk/README_zh.md](../README_zh.md)
- 规范化 JSON 与签名字节规则（与 Java 共享的真源）：[A4P-java-sdk/docs/serialization_and_signature_rules_zh.md](../../A4P-java-sdk/docs/serialization_and_signature_rules_zh.md)
- Java 侧实现：[A4P Java 快速开始](../../A4P-java-sdk/docs/quick-start_zh.md)

---

## 返回导航

- [返回文档首页](../../docs/README.md)
- [构建与测试指南](../../docs/zh/how-to/build-and-test.md)
- [生态架构说明](../../docs/zh/explanation/architecture.md)
