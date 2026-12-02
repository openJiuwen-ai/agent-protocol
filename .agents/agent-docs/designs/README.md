---
title: 设计资产
author: null
id: README
type: D
modules: []
files: []
---

# 设计资产

本目录保存 agent-protocol 各项目及跨仓设计。设计规则与模板由
[`jw-design`](../../skills/jw-design/SKILL.md) 提供，开发记忆与交付生命周期由
[`jw-dev`](../../skills/jw-dev/SKILL.md) 维护。

| 目录或文件 | 用途 |
|---|---|
| `proposals/` | 起草、评审、已批准待开发或已否决设计 |
| `active/` | 已批准并实际进入开发的设计 |
| `archive/` | 已交付、被取代或终止的设计 |
| `INDEX.md` | 自动生成的模块目录索引，模块内按生命周期展示 |
| `REGISTRY.md` | 历史 SDD 编号台账（本仓无历史编号，新设计不取号） |

新设计使用 `D-YYYYMMDD-HHMM-<slug>/design.md`，时间为 Asia/Singapore、精确到分钟。
主题属于完整标识，建档后不随评审或阶段迁移改名。
有标准 frontmatter 的阶段设计进入自动索引。

新设计是开发前资产，使用 jw-design 的唯一 design.md 模板；管理字段留在设计 frontmatter，
评审与方案修订按日期记录，不要求递增版本。开发后的实施、实际决策、偏差和验证证据写入 features，
不回填设计；设计保留验证方案与通过条件。
`modules` 以项目目录为一级路径（如 `AgentRegistry/a2x_registry`、`openjiuwen-e2a/e2a`），不省略项目前缀，跨仓模块保留仓库前缀。
跨模块设计在各模块下展示；缺少该字段的设计归入“未分类”，`domain` 仅作为领域信息保留。

全局设计文档（overview / architecture）尚未建立；架构事实以各项目 AGENTS.md、docs 与代码为准，建立后在此登记入口。

从仓库根目录生成索引（复用任一含 PyYAML 的项目 `.venv`）：

```bash
python .agents/skills/jw-design/scripts/generate_index.py --root .agents/agent-docs/designs
```

specs 是当前契约（`specs/<project>/`），features 是特性落地记忆，bugfix 是故障档案（`bugfix/<project>/`），
分别位于 `../specs/`、`../features/`、`../bugfix/`。设计状态不替代代码事实与验证结果。