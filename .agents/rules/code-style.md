# Code Style Rules（agent-protocol 多语言总则）

本仓各项目语言/工具链不同，**以目标项目 AGENTS.md 与其已配置工具为准**；本文件只列跨项目总则。
新增代码遵守规则，存量代码不顺手重构。

## 通用

- 保持修改处的现有风格；一次改动只针对一个项目。
- 不运行仓库未配置的格式化工具或静态检查，也不在任务中临时引入新工具链。

## Python 项目（A4P-python-sdk / AgentRegistry / intelli_router / openjiuwen-e2a）

- 遵循 PEP 8，新增公共 API 使用类型注解；版本要求以各项目 pyproject.toml 为准。
- 库代码不用 `print()`，使用各项目既有 logging 入口。
- 不新增跨项目 import；optional extras 不得因顶层 import 变成强制依赖。
- openjiuwen-e2a 保持零运行时依赖（纯标准库）。

## Java 项目（A4P-java-sdk）

- Java 17；javadoc doclint 强制，公共 API 注释需通过 doclint。
- 序列化/签名遵循 A4P-java-sdk/docs/serialization_and_signature_rules.md，与 Python/ArkTS SDK 保持一致。

## ArkTS 项目（A4P-arkts-sdk）

- `code-linter.json5` 是已配置的 lint（@performance/@typescript-eslint recommended + @security 加密规则），按其执行。
- 由 Java SDK 移植而来，共享 canonical JSON 与错误码；改动需核对源实现。

## C++ 项目（A2A / MCP）

- C++17，CMake>=3.15；保持修改处现有风格。
- A2A 的 `.clang-format` 已配置，按其执行；MCP 无格式化配置，全局 `-Wall -Werror`，新增代码零警告。
- 依赖沿系统包优先 + FetchContent 的既有机制，不引入新的包管理方式。