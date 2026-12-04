---
description: Project instructions for AI coding assistants in A4P-arkts-sdk.
---

# A4P-arkts-sdk

A4P 授权协议 HarmonyOS ArkTS SDK（HAR 库，模块 `a4p`），由 Java SDK 移植，共享 canonical JSON 与错误码。
先读根 `AGENTS.md` 与 `.agents/skills/jw-coding-flow/SKILL.md`，再按本文件执行。

## Facts

- hvigor 构建；SDK 5.0.0(12)（`build-profile.json5`）；模块版本见 `a4p/oh-package.json5`。
- 测试框架 @ohos/hypium；`code-linter.json5` 是已配置 lint
  （@performance / @typescript-eslint recommended + @security 加密规则），按其执行。

## Layout

- `a4p/src/main/ets/api/`：公共 API。
- `a4p/src/main/ets/internal/`：内部实现。
- `a4p/src/main/ets/models/`：协议模型。
- `a4p/src/test/`、`a4p/src/ohosTest/`：本地与设备侧测试。

## Commands

- Build: `bash scripts/build.sh`（ohpm install → assembleHar → genOnDeviceTestHap；
  需外部 HarmonyOS SDK 与 java，缺前提如实说明，不写成已通过）
- 设备侧测试需真机/模拟器环境，未执行项单独记录。

## Boundaries

- wire 1.0、canonical JSON 与错误码与 A4P-python-sdk / A4P-java-sdk 共享；
  移植改动需核对 Java 源实现与测试向量，不以本 SDK 通过推断其余一致。
- 加密/签名实现遵守 code-linter 的 @security 规则；密钥材料不落日志。
- 不依赖仓内其它项目。

## Docs & Memory

- 开发过程资产在仓根 `.agents/agent-docs/`；`modules` 用 `A4P-arkts-sdk/<path>`，
  spec 放 `specs/A4P-arkts-sdk/`，bugfix 放 `bugfix/A4P-arkts-sdk/`。