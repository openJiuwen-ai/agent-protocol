# Git Workflow Rules（agent-protocol）

依据仓内提交历史与协作约定整理。

## 提交

- Conventional Commits + 项目 scope：`fix(a4p): ...`、`fix(registry): ...`、`feat(e2a): ...` 等；
  scope 用项目短名（a4p / registry / router / e2a），描述中英文均可，保持与项目历史一致。
- 合入提交的 `!MR号` 前缀由平台生成，本地提交不自行添加。
- 一个提交/PR 只做一件事，只针对一个项目，不混入无关格式化或重构。
- 所有提交先展示具体计划并取得用户确认；不自动提交、推送或创建 PR。

## 分支

- 特性/修复/文档分支按仓内现有习惯命名（如 `feat/`、`fix/`、`docs/`），从上游基线拉出。
- 推送与 PR 按仓库授权与用户确认执行。

## 文档同步

- 公共行为变化同步各项目 API/用户文档（API.md、docs/、README）与示例；审视口径见 `.agents/skills/jw-docs/SKILL.md` 的触发对照。
- 开发过程资产（D/F/B/S）按 `.agents/skills/` 流程维护；`modules` 以项目目录为一级路径。
- 文档不写入个人信息与本机绝对路径；作者未确认前 frontmatter author 保持 null。