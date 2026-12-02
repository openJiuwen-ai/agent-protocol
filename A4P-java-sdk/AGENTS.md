---
description: Project instructions for AI coding assistants in A4P-java-sdk.
---

# A4P-java-sdk

A4P 授权协议 Java SDK（Maven `io.openjiuwen:a4p-java-sdk`），支付意图协议 wire 1.0。
先读根 `AGENTS.md` 与 `.agents/skills/jw-coding-flow/SKILL.md`，再按本文件执行。

## Facts

- Java 17；parent-pom.xml + revision 版本管理；依赖 jackson-databind、java-json-canonicalization。
- JUnit5 + Surefire + JaCoCo；javadoc doclint 强制，公共 API 注释必须通过 doclint。
- 无 checkstyle/spotless；不引入未配置的静态检查。

## Layout

- `src/main/java/io/openjiuwen/a4p/`：扁平公共面（A4p、Models、CanonicalJson、Signer、Accounting 等）。
- `src/test/java/`：测试。
- `docs/API.md`、`docs/serialization_and_signature_rules.md`（含中文版）：接口与序列化/签名规则。

## Commands

- Build: `bash scripts/build.sh`
- Unit tests: `bash scripts/ut.sh`（产出 junit.xml / HTML / JaCoCo 报告）
- 仓级入口：`bash ../scripts/run-ut.sh`（java）

## Boundaries

- wire 1.0、canonical JSON 与错误码与 A4P-python-sdk / A4P-arkts-sdk 共享；
  改序列化/签名规则需核对三语言实现与测试向量。
- 序列化/签名行为以 `docs/serialization_and_signature_rules.md` 为准；行为变化同步文档与测试向量。
- 公共 API 变化同步 `docs/API.md`；javadoc 注释保持可通过 doclint。
- 不依赖仓内其它项目。

## Docs & Memory

- 开发过程资产在仓根 `.agents/agent-docs/`；`modules` 用 `A4P-java-sdk/<path>`，
  spec 放 `specs/A4P-java-sdk/`，bugfix 放 `bugfix/A4P-java-sdk/`。