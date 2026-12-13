# the-guard

[![MIT 许可证](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](pyproject.toml)
[![零运行时依赖](https://img.shields.io/badge/runtime_dependencies-0-green.svg)](pyproject.toml)
[![skills.sh](https://img.shields.io/badge/skills.sh-sensebeing%2Fthe--guard-black)](https://skills.sh/sensebeing/the-guard)
[![GitHub stars](https://img.shields.io/github/stars/sensebeing/the-guard?style=social)](https://github.com/sensebeing/the-guard/stargazers)

**让团队里的每个人，都能放心用 AI 写代码。**

面向 AI 研发团队的架构护栏与独立审查门禁。

现在任何人都能用 AI 写出能跑的代码，真正的难点是守住代码库的架构一致。一个功能哪怕通过了测试，背后也可能把业务规则塞进了错误的服务、复制了一套状态机，或者在上线新逻辑后留着旧的写入路径继续污染数据。

`the-guard` 把团队的架构规则放进仓库：AI 动笔前先读边界契约，改代码时用确定性拓扑棘轮拦截违规，合入前再拉起一个独立 Agent 对已提交代码做对抗式架构审查。

| 没有 `the-guard` | 接入 `the-guard` |
| --- | --- |
| 编码 Agent 在前端组件里重算了一遍订单状态规则，或者在报错的查询外包了一层重试。单元测试和 Linter 全部通过，这种偷懒补丁被合入 `main`。 | 编码 Agent 动笔前先读取 `AGENTS.md` 与模块职责文档；开发时 `guard check` 拦截越界导入与 SQL 写归属违规；合入前 `guard review` 拉起独立审查 Agent，依据 `guard.single-source-of-truth` 要求在唯一 Owner 边界内从源头修复。 |

[English](README.md) · [快速开始](#快速开始) · [预设与规则](#四档预设与-14-条工程质量规范) · [日常工作流](#日常工作流) · [配置参考](#配置参考) · [技能入口](skills/the-guard/SKILL.md) · [接入指南](skills/the-guard/references/setup.md) · [基准评测](#基准评测)

## 30 秒上手：复制给你的 Agent

把下面这段话发给 Claude Code、Codex、Cursor、Antigravity 或 Orca：

```text
请为当前仓库安装并配置 https://github.com/sensebeing/the-guard。
安装全局 CLI（`uv tool install git+https://github.com/sensebeing/the-guard`），
安装技能（`npx skills add sensebeing/the-guard --global --agent '*'` 或从本地检出目录创建软链），
然后按 skills/the-guard/references/setup.md 引导我选择接入模式（core、full、distill 或 hybrid）并完成 guard check 验证。
```

## 为什么做这个工具

在我们团队，产品设计师每天都用她自己的 ChatGPT 和 Coding Agent，把她自己提的产品需求直接实现到生产代码里。当设计师、产品经理、业务专家和工程师都能用各自顺手的 AI 直接提需求、改代码、发生产时，不可能靠一位资深架构师跟在每个人身后盯每一次提交。

单元测试能验证功能，Linter、格式化工具和静态扫描能检查代码风格与常见缺陷。但就算 CI 全绿，传统工具也判断不了前端组件是不是把后端的状态机重写了一遍，或者一次故障修复是不是只在错误的数据模型上又套了一层重试。

`the-guard` 把这些架构要求直接写进仓库：哪项业务决策归哪个模块唯一负责，新路径替换旧路径时哪些旧表和旧分支必须一并删除，以及改动是否真正从源头解决了问题。

## 三道防线，同一套规则

| 阶段 | 防线 | 作用 |
| --- | --- | --- |
| 1. 写代码前 | `AGENTS.md` / `CLAUDE.md` 前置契约 | 在编码 Agent 动笔前提供工程规则清单与各模块的职责边界文档。 |
| 2. 开发过程中 | 确定性拓扑检查与技术债棘轮 | 通过 `guard check` 检查模块导入边界、SQL 表独占写权限、退役表清理与 AST 反模式；对历史遗留文件实行只减不增的棘轮控制。 |
| 3. 合入主干前 | 独立 Agent 对抗式架构审查 | 通过 `guard review` 拉起另一个独立 Agent（`codex`、`claude` 或 `agy`），基于已提交的 Git 快照质询职责归属、端到端调用链与过度设计，通过后签发合入回执。 |

## 快速开始

### 1. 安装

在 Python 3.11+ 与 Git 环境中安装一份全局 `guard` CLI，供本地审查与钩子共用，
独立于项目的 `.venv`。

```sh
uv tool install git+https://github.com/sensebeing/the-guard
```

为 Claude Code、Codex、Cursor、Gemini CLI、GitHub Copilot 或 Windsurf 安装技能（`$the-guard`）：

```sh
npx skills add sensebeing/the-guard --global --agent '*'
```

在 Claude Code 中也可以通过插件市场安装：

```text
/plugin marketplace add sensebeing/the-guard
/plugin install the-guard@the-guard
```

CLI 无外部运行时依赖；独立架构审查会调用本机已安装并登录的 `codex`、`claude` 或 `agy` CLI。

### 2. 初始化

在 Git 仓库根目录下运行：

```sh
guard init --preset core
guard topology sync
guard check --policy-only
```

这会安装四条核心规则（架构简洁、唯一真源、服务边界、代码组织），扫描仓库模块清单并校验策略配置。

如需直接安装完整 14 条工程质量规则并启用本地 `pre-push` 门禁：

```sh
guard init --preset full --with-hooks
```

选择变更如何合入 `main`：`--integration-mode` 显式指定，缺省时由安装开关推导：

| 模式 | 安装方式 | 合入边界 |
| --- | --- | --- |
| `local-hooks` | `guard init --with-hooks` | 本地 `pre-push` 钩子在推送主分支前核验该范围的 `GO` 回执。 |
| `github-pr` | `guard init --with-github-workflow` | 推送功能分支、创建 GitHub PR，用 `guard review --github-pr <owner/repo#number>` 默认以静默 `"the-guard review"` GitHub Check Run（`the-guard-reviewer[bot]`）发布审查，再用 `gh pr merge` 合入；本地 `pre-push` 钩子仍会拒绝直接推送主分支。 |
| `both` | `guard init --with-hooks --with-github-workflow` | 安装 GitHub PR 审查工作流，直接推送主分支仍需本地 `GO` 回执。 |

GitHub PR 模式会写入 `.github/workflows/the-guard-review.yml`（含 `checks: write` 与 `pull-requests: write`），需要 `THE_GUARD_APP_ID` 与 `THE_GUARD_PRIVATE_KEY` 仓库密钥。`--github-pr` 默认发布静默的 **GitHub Check Run**（`check-run`，携带行内 annotations 与完整 findings，避免频繁触发 PR 审查邮件；独立审查发布为 `the-guard review`，确定性快照检查 `guard check` 发布为 `the-guard check`），要求 GitHub App 或 Actions Token 具备 `checks: write` 权限；如需切回 PR 评论模式，可在 `.guard/config.json` 配置 `review.github_publish_mode: "pr-review"` 或显式传 `--github-publish-mode pr-review`。

自定义 `pre-push` 钩子应先用 `git rev-parse --show-toplevel` 解析工作区根目录，再清除
`GIT_DIR`、`GIT_WORK_TREE` 等继承的 [Git 仓库定位变量](src/the_guard/git_helpers.py)。调用全局
`guard hook main-push-gate --repo-root "$top"`，并透传 Git 从 stdin 提供的完整引用更新列表。

### 3. 或通过技能交互式接入

在编码 Agent 中调用 `$the-guard`（或 `/the-guard`）并参考 [skills/the-guard/references/setup.md](skills/the-guard/references/setup.md)，即可按提示选择 `core`、`full`、`distill` 或 `hybrid` 接入模式。

## 四档预设与 14 条工程质量规范

| 模式 | 适用场景 | 包含内容 |
| --- | --- | --- |
| `core` | 推荐默认（4 条规则） | 不依赖具体技术栈的通用架构不变量：唯一真源、架构简洁、服务边界、代码组织。 |
| `full` | 生产全栈（14 条规则） | 全部 4 条核心规则，再加 10 条专项规则，覆盖数据建模、SQL 与调用拓扑效率、事件驱动执行、过程附属信息分离、显式失败处理、前端设计系统消费、Agent/Skill/Prompt 合同、LLM 输入输出合同、工具 Schema 编写及常驻测试质量。 |
| `distill` | 从代码库提炼 | `guard distill` 扫描现有模块、工具链与代码样本，由 Agent 提炼贴合当前代码库的规则。 |
| `hybrid` | 核心规则 + 代码库拓扑 | 4 条核心规则，加上从代码库提炼的模块边界、SQL 表归属与退役表棘轮。 |

`core` 和 `full` 是 `guard init --preset` 的内置选项，`distill` 与 `hybrid` 由 Agent 引导完成。扫描结果仅作候选依据，将项目边界设为阻塞规则前需先确认 Owner。

### 核心预设（4 条）

| 规则 | 守护领域 | 核心不变量 |
| --- | --- | --- |
| `guard.architecture-simplicity`<br>[架构简洁](src/the_guard/presets/rules/architecture-simplicity.md) | 职责归属与写收敛 | 每项职责与写入决策只有一个明确 Owner；在写入时收敛，读取直接消费权威结果，不加写锁、不反查重算；删除被替代的机制，不叠加防御性复查。 |
| `guard.single-source-of-truth`<br>[唯一真源](src/the_guard/presets/rules/single-source-of-truth.md) | 权威状态与单轨切流 | 每条业务规则、状态机、词表和过滤条件只有一个可执行定义；同一次变更完成读切流与旧逻辑删除，不保留双轨兜底读取。 |
| `guard.service-boundaries`<br>[服务边界](src/the_guard/presets/rules/service-boundaries.md) | 模块边界契约 | 各模块只承担其 Owner 合同声明的职责；共享库和 UI 不复制垂直领域的业务逻辑。 |
| `guard.code-organization`<br>[代码组织](src/the_guard/presets/rules/code-organization.md) | 职责内聚与无环依赖 | 模块、类、方法职责内聚，依赖无环，导入置于顶层，并删除死代码；不机械拆文件，不通过 MRO 遮蔽同名方法。 |

### 完整预设新增（10 条）

| 规则 | 守护领域 | 核心不变量 |
| --- | --- | --- |
| `guard.data-modeling`<br>[数据建模](src/the_guard/presets/rules/data-modeling.md) | Schema 与退役表清理 | Schema 归属明确、语义稳定；派生数据不成为竞争真源；退役表只做删除清理。 |
| `guard.database-query-efficiency`<br>[数据库查询效率](src/the_guard/presets/rules/database-query-efficiency.md) | 调用扇出、N+1 与锁纪律 | 控制端到端调用扇出与 SQL 成本；单次操作不重复只读拉取，循环内不做 N+1 异步读取，数据库锁内不调用 RPC/LLM；无锁结算采用 CAS 或版本校验。 |
| `guard.event-driven-execution`<br>[事件驱动执行](src/the_guard/presets/rules/event-driven-execution.md) | 事件驱动与异步队列水位 | 由真实事件或消息驱动执行；异步队列保证单水位发现、逐行终态结算和防饥饿；不使用未经批准的轮询或定时器。 |
| `guard.process-adjunct-not-truth`<br>[过程附属信息，不是业务真相](src/the_guard/presets/rules/process-adjunct-not-truth.md) | 业务真源与过程元数据分离 | 构建指纹、提示词版本与运行时元数据属于过程附属信息，不是业务真相；恢复与续跑依据业务义务和安全可重试性。 |
| `guard.no-silent-fallback`<br>[禁止静默兜底](src/the_guard/presets/rules/no-silent-fallback.md) | 显式失败隔离 | 不编造事实，不用静默默认值掩盖失败；隔离未知部分，只阻断受影响的不安全操作。 |
| `guard.frontend-product-surface`<br>[前端产品界面](src/the_guard/presets/rules/frontend-product-surface.md) | 设计系统消费链 | 按设计系统、通用组件到页面的顺序消费；业务状态、导航与展示各归其主。 |
| `guard.agent-skill-prompt`<br>[Agent、Skill 与 Prompt 合同](src/the_guard/presets/rules/agent-skill-prompt.md) | 提示词与运行时门禁对称 | 技能、提示词、工具 Schema 与运行时门禁保持对称；运行时注入确定性上下文，代码执行硬安全门禁，提示词不复制状态机或 Schema。 |
| `guard.llm-contract-quality`<br>[LLM 输入与合同质量](src/the_guard/presets/rules/llm-contract-quality.md) | 模型输入输出契约 | 模型输入区分已确认事实与候选信息；归一化合法变体，保留解析与拒绝诊断，不猜测身份或业务事实。 |
| `guard.tool-authoring`<br>[工具编写](src/the_guard/presets/rules/tool-authoring.md) | 扁平工具 Schema 与生命周期 | 每个工具只负责一个领域资源，授权语义一致；使用扁平、按 action 区分的 Schema，不嵌套信封、不用平行数组或开放字典；只暴露意图参数，退役工具端到端删除。 |
| `guard.test-case-quality`<br>[测试用例质量](src/the_guard/presets/rules/test-case-quality.md) | 高信噪比不变量测试 | 常驻测试守护核心业务不变量并说明失败含义；断言可观察行为，不只验证 mock 调用，也不镜像源码文本。 |

## 日常工作流

```mermaid
flowchart TD
    A["贡献者（设计师 / PM / 工程师）+ 顺手的 AI"] --> B["读取 AGENTS.md 与模块职责文档"]
    B --> C["实现需求并运行 guard check"]
    C --> D["在功能分支提交代码"]
    D --> E["运行 guard review 独立架构审查"]
    E -->|发现架构违规或表象补丁| F["从源头重构修复，或附合同证据发起抗辩"]
    F --> D
    E -->|签发 GO 审查回执| G["guard check-push / pre-push hook 校验回执"]
    G --> H["放心合入主干并交付"]
```

1. 编码 Agent 在修改前先读取根策略 `AGENTS.md` 与所触及模块的职责文档。
2. 开发过程中运行 `guard check --base origin/main`，及时拦截跨层引用或 AST 违规。
3. 在功能分支提交代码后运行 `guard review`，由另一个独立审查会话对本次已提交的改动做架构审查。
4. 遇到阻塞项时，从架构源头修正整类问题；如果现有实现确实符合模块合同，可用 `guard review --note "<代码位置与合同证据>"` 提交证据发起抗辩。
5. 推送主分支前，通过 `guard check-push`（或 `--with-hooks` 安装的 `pre-push` 钩子）核验本地 `GO` 回执。
6. 在 GitHub PR 模式（`review.integration_mode=github-pr`）下，推送功能分支、用 `gh pr create` 创建 PR，以 `guard review --github-pr <owner/repo#number>` 发布独立审查，再用 `gh pr merge` 合入；直接推送 `main` 会被拒绝。`both` 模式同时提供 PR 工作流，但直接推送主分支仍受本地 `GO` 回执门禁约束。

### 日常场景示例

假设设计师让她的 Coding Agent 在页面上加一个订单状态标签，Agent 直接在前端组件里写了一段状态判断逻辑，而这项状态计算本来由后端订单服务唯一负责。

传统 Linter 看到语法和类型合法就会放行。`guard check` 会拦截前端对内部存储层的越界引用，`guard review` 则对照订单服务的职责合同，依据 `guard.single-source-of-truth` 指出前端重复实现了状态机，要求改为读取后端返回的字段。设计师把这条反馈发回给她的 Agent，改成直接读取后端字段，重跑 `guard review` 拿到 `GO` 回执后即可合入主干。

### GitHub Action

在工作流中使用 `sensebeing/the-guard@main` 运行检查并发布 PR 审查。`guard init --with-github-workflow` 会把该模板写入 `.github/workflows/the-guard-review.yml`。

```yaml
- uses: sensebeing/the-guard@main
```

## 与现有工具如何配合

| 工具类别 | 擅长解决什么 | `the-guard` 补充什么 |
| --- | --- | --- |
| Linter 与格式化工具（[Ruff](https://github.com/astral-sh/ruff)、ESLint） | 检查语法、代码风格、格式化与局部代码缺陷。 | 跨模块的业务职责归属判定与架构审查。 |
| 静态与安全扫描器（[Semgrep](https://github.com/semgrep/semgrep)） | 基于模式匹配的安全漏洞与已知缺陷扫描。 | 将编码前 Agent 指令、模块职责文档与合入前独立审查串成闭环。 |
| 依赖校验工具（[dependency-cruiser](https://github.com/sverweij/dependency-cruiser)） | 特定语言的依赖图与导入规则检查。 | Python 与 Swift 拓扑棘轮，配合 LLM 架构审查。 |
| 编码 Agent（ChatGPT、Claude Code、Codex） | 编写功能、重构代码、定位问题。 | 引入独立审查会话，在代码合入 `main` 前拦截偷懒补丁与架构退化。 |
| AI PR 审查器与上下文图谱（CodeRabbit、Greptile、PR-Agent、code-review-graph） | PR 差异缺陷挖掘、摘要与 AST 调用图检索。 | 用一套共享合同串起编码前的 `AGENTS.md` 与模块 Owner 文档；编辑时以零 Token 拓扑与技术债棘轮拦截退化；合入前做带本地推送回执的对抗式审查。 |

## 基准评测

本文采用两条轨道：轨道 1 是 [benchmarks/guardbench.py](benchmarks/guardbench.py) 中可复现的 GuardBench（Codex 评测使用 `gpt-6.1-sol, effort=medium`）；轨道 2 使用 Martian 公开的 50-PR [code-review-benchmark](https://github.com/withmartian/code-review-benchmark) 全集。完整分析与分仓库明细见 [benchmarks/README.md](benchmarks/README.md)。

### 轨道 1 - GuardBench

7 个多服务提交包含 12 项违规，比较 7 个工具：Ruff、Semgrep 1.185、code-review-graph、确定性 guard check、Claude Code 裸审查、Codex 6.1 裸审查，以及完整的 the-guard。

| 工具 | 腐化案例检出 | 违规召回 | Clean case-7 误报 | 噪音 / 反架构修复 | 规则 ID 归因 |
| --- | ---: | ---: | ---: | --- | ---: |
| Ruff | 0/6 | 0/12 | 0 | 0 | 0% |
| Semgrep 1.185.0 | 0/6 | 0/12 | 0 | 0 | 0% |
| code-review-graph | 0/6 | 0/12 | 0 | 0 | 0% |
| guard check | 4/6（66.7%） | 5/12（41.7%） | 0 | 0 | 100% |
| Claude Code 裸审查 | 6/6 | 11/12（91.7%） | 0 | 6 条推测性发现（24%） | 0% |
| Codex 6.1 裸审查（gpt-6.1-sol） | 6/6 | 7/12（58.3%） | 0 | 1 条反架构 build_sha 修复建议（案例 6） | 0% |
| the-guard 完整门禁（gpt-6.1-sol） | 6/6 | 12/12（100%） | 0 | 0（12/12 对齐根因） | 100% |

### 轨道 2 - 真实开源 PR

完整的 50 个 PR Martian 评测产物发布在 [sensebeing/code-review-benchmark](https://github.com/sensebeing/code-review-benchmark)，包括 [benchmark_data.json](https://github.com/sensebeing/code-review-benchmark/blob/main/offline/results/benchmark_data.json) 和[交互式仪表板](https://github.com/sensebeing/code-review-benchmark/blob/main/offline/analysis/benchmark_dashboard.html)。


Martian 的 50 个 PR 汇总结果如下：

| 产品 | Precision | Recall | F1 |
| --- | ---: | ---: | ---: |
| **the-guard（full + agy gemini-4-carbon-high，Core 158）** | **59.1%** | **75.9%（第 1）** | **66.5%（第 1）** |
| **the-guard（full + agy gemini-4-carbon-high，All-173）** | **59.7%（第 1）** | **71.1%（第 1）** | **64.9%（第 1）** |
| **the-guard（full + agy gemini-4-carbon-high，Strict 139）** | **56.9%** | **77.0%** | **65.4%** |
| Cubic v2 | 57.8% | 57.8% | 57.8% |
| Qodo Extended v2 / PR-Agent | 58.9% | 55.5% | 57.1% |
| Augment | 50.8% | 58.4% | 54.3% |
| Qodo v2 | 47.5% | 59.5% | 52.8% |
| Cursor BugBot | 52.8% | 43.4% | 47.6% |
| GitLab Duo | 46.9% | 47.4% | 47.1% |
| Devin Review | 59.3% | 38.7% | 46.9% |
| Greptile v4.1 | 44.7% | 48.6% | 46.5% |
| Gemini Code Assist v2 | 40.3% | 51.4% | 45.2% |
| GitHub Copilot Review v2 | 35.2% | 63.0% | 45.1% |
| Sourcery | 38.1% | 49.7% | 43.1% |
| Claude Code | 42.3% | 41.0% | 41.6% |
| CodeRabbit | 30.7% | 60.1% | 40.6% |

用 python3 benchmarks/guardbench.py 复现轨道 1；除非传入 --with-review，否则不消耗模型 Token。

## 设计原则

1. `guard.single-source-of-truth`：每条业务规则、状态机、词表和分类逻辑只有一个权威定义，UI、技能与下游模块直接消费结果，不各自重算。
2. `guard.architecture-simplicity`：在唯一 Owner 边界内解决根因；替换旧机制时在同一提交内完成读切流与旧代码、旧表清理，不叠重试、开关或新旧双读分支。
3. 守住真实安全边界：简化代码时保留跨信任边界与写入落点上的鉴权、租户隔离、并发锁、幂等与事务完整性保护。
4. 重证据而非形式：审查必须给出具体代码路径与合同依据；当实现本身正确时，可通过 `guard review --note` 提交证据消除误报，无需做表面修改。

详见[核心规则定义](src/the_guard/presets/rules/architecture-simplicity.md)与完整 14 条规则的[预设目录](skills/the-guard/references/preset-catalog.md)。

## 独立架构审查

`the-guard` 自动探测本机可用的 Agent CLI（默认顺序为 `codex > agy > claude`），并基于已提交的 Git 快照执行审查：

```sh
guard probe --priority-order codex,agy,claude
guard probe --provider-model codex=gpt-6.1-sol:high
guard review --provider codex
guard review --json --github-pr owner/repo#123
guard review publish-github --pr owner/repo#123 --input-json review.json --json
guard review run --force
guard review check-push
```

首次审查会读完变更范围内的全部文件批次，一次性列出所有高置信度阻塞项。同一分支后续复审会续接已验证的审查会话，核查前序问题是否解决以及新增差异。审查提示词将读取范围限制在已提交的 Git 快照（`base..head`），禁止审查会话写文件、跑测试或派发子 Agent。审查回执（`the-guard-receipt/v1`）按 Git stable patch ID 与补丁摘要保存在 `.git/the-guard-receipts/` 下。分支 rebase 后，契约与补丁均匹配时可复用回执。

三种引擎的默认推理力度都是 `high`。Agy 通过标准输入接收 `stream-json` 提示词，提示词大小不受命令行参数长度限制。引擎发生持久故障时，`provider_cooldowns` 默认记录 15 分钟的冷却期。新审查按配置顺序优先尝试未冷却的引擎，`guard probe --reprobe` 可清空冷却记录。`--provider` 和 `THE_GUARD_REVIEW_PROVIDER` 只调整当次调用的首选顺序，不写入引擎配置。

分支 rebase 后补丁相同，且触达模块的边界文档或 `boundary_docs` 列表有更新时，符合条件的会话会增量复核变更，仍须重新取得回执。若无法提供可核查的差异，则重新执行全量审查。快照文档按 UTF-8 字节计量，主要责任文档单份上限为 60,000 字节，其他文档单份上限为 24,000 字节，总预算为 180,000 字节。

审查元数据和 `index.jsonl` 记录 `prompt_bytes`，以及已设置的 `model` 和 `effort`。全局最近 10 次运行的日志在工作区删除后仍保留。每个活跃工作区还保留距最新运行不超过 7 天的最多 4 次运行日志。

## 配置参考

`.guard/config.json` 为可选项。默认情况下，`guard` 直接读取 `AGENTS.md` 中的策略清单。需要定制目录、审查范围或声明式拓扑约束时，可在仓库根目录配置 `.guard/config.json`（多服务完整样板见 [examples/config.example.json](examples/config.example.json)）：

```json
{
  "manifest_file": "AGENTS.md",
  "detail_dir": "docs/standards/rules",
  "main_branch": "main",
  "review": {
    "blueprint_globs": ["docs/design/*.md"],
    "operational_ledgers": ["CHANGELOG.md"]
  },
  "topology": {
    "modules": [{"path": "src/legacy_jobs", "retired": true}],
    "forbidden_imports": [{"scope_prefixes": ["src/ui/"], "imports": ["internal.storage"]}],
    "exclusive_sql_owners": [
      {
        "table": "jobs",
        "owners": ["src/storage/jobs.py"],
        "rule_id": "guard.single-source-of-truth",
        "message": "Use the jobs owner API."
      }
    ],
    "retired_tables": [
      {"scope_prefixes": ["src/"], "tables": ["old_jobs"], "rule_id": "guard.data-modeling"}
    ],
    "forbidden_patterns": [
      {
        "scope_prefixes": ["src/ui/"],
        "literal_or_regex": "/private-owner-state",
        "literal": true,
        "rule_id": "guard.service-boundaries",
        "message": "Consume the public owner projection."
      }
    ]
  }
}
```

可选的 `review.integration_mode` 取值为 `local-hooks`、`github-pr` 或 `both`，决定 `guard init` 记录的合入边界以及 `pre-push` 门禁的执行方式。
可选的 `review.github_publish_mode` 取值为 `check-run`（默认，静默发布 GitHub Check Run，需 `checks: write` 权限）或 `pr-review`（显式发布 PR 评论）；命令行 `--github-publish-mode` 优先于配置文件。

策略清单嵌在 `AGENTS.md` 的 `<!-- the-guard-policy:start -->` 与 `<!-- the-guard-policy:end -->` 之间：

```yaml
schema: the-guard-policy/v1
rules:
  - id: guard.service-boundaries
    severity: block
    scope: [backend, frontend]
    summary: Each module owns only its declared responsibilities.
    details: docs/standards/rules/service-boundaries.md
    checker: static-plus-review
```

确需在代码中豁免某处静态检查时，可添加不少于 8 个字符的具体原因说明：
`# guard-exempt guard.architecture-simplicity: concrete reason here`

审查参数可通过环境变量 `THE_GUARD_REVIEW_CONFIG`、`THE_GUARD_REVIEW_PROVIDER`、`THE_GUARD_REVIEW_MODEL`、`THE_GUARD_REVIEW_EFFORT`、`THE_GUARD_REVIEW_COOLDOWN_SECONDS`、`THE_GUARD_REVIEW_STALL_SECONDS`、`THE_GUARD_REVIEW_HEARTBEAT_SECONDS`、`THE_GUARD_REVIEW_MAX_SECONDS` 与 `THE_GUARD_REVIEW_LOG_DIR` 覆盖，提供者探测结果默认保存在 `~/.config/the-guard/review-agent.json`。
自动更新的状态和日志也默认保存在 `~/.config/the-guard`。更新器下次使用默认目录运行时会迁移旧状态。更新日志达到 512 KiB 时轮转，并保留一份备份。调度更新后的 30 秒内跳过 Git 与包哈希检查。全局工具已同步时，后台更新间隔为 6 小时。

`review.blueprint_globs` 默认为空，可通过仓库相对路径模式启用任务蓝图发现。`review.operational_ledgers` 指定发现时排除的文件，默认为 `["CHANGELOG.md"]`。一跳引用检索读取匹配蓝图的全文，其他 Markdown 仅检索当前分支差异中的增删行。增量审查优先展示已修改蓝图的有界差异，最多预览 4 份新发现的蓝图，剩余蓝图通过修订索引查阅。未变更锚点超过 12 条或 4,000 UTF-8 字节时以计数摘要展示。已审阅的蓝图在发现配置变更后仍保留修订历史。

标为 `retired: true` 的模块路径只允许删除文件，并禁止声明依赖与外部导入。模块退役时也会检查仓库中未变更的调用方。

## 拓扑检查与命令参考

```sh
guard distill --repo-root . --json
guard topology sync --repo-root .
guard topology check --base origin/main
guard topology audit --repo-root . --json
guard check --file src/api.py --file app/Screen.swift --json
```

用 `topology.layers` 声明各层允许依赖的目标层，例如
`{"core": [], "plugin": ["core"]}`；未显式允许时，同层插件也不得互相导入。
模块路径支持目录和 `src/core/config.py` 这样的单文件。
为模块填写 `layer`、单一职责 `role`、`dependencies` 与 `boundary_docs`，
并用 `topology.architecture_docs` 声明根蓝图；文档路径必须相对仓库且不能越界。
开启 `enforce_module_dependencies: true` 后，未声明的仓内导入会被拦截。
配置加载时也校验声明依赖的层级方向，不能通过修改依赖清单放行向上依赖。
Python AST 与 JS/TS 字面量导入共用模块解析，覆盖相对路径、多行导入、再导出、
`require` 和动态 `import`；歧义包别名和计算生成的路径不解析，需要用明确路径建立可检查的依赖。

`topology sync` 保留职责与边界文档；配置了层级或依赖约束时，也保留人工声明的依赖。
两项同时开启时，新发现模块先作为 `unregistered_modules` 输出，需显式分配层级并填写非空职责后再登记。
`topology audit` 扫描仓库文本文件，包括未改动的历史代码，报告违规、缺失的声明边界文档、
未登记模块与未使用的声明依赖。陈旧依赖检查仅适用于包含 Python/JS/TS 生产源码、
且其余文件仅为已知文档或配置类型的模块；存在未支持的组件文件时也不推断没有导入。
生产路径排除只作用于语言和模块依赖检查，显式配置规则仍按各自声明的范围检查。违规或缺失文档会导致失败；启用层级或依赖约束时，
未登记模块与陈旧依赖也会导致失败。退出码为 0（通过）或 2（失败）。
分支范围的 `guard check` 和 `guard topology check` 阻断新增的声明文档缺失与失效依赖，
未触及的历史声明仍按基线保留。启用治理后，编辑的生产文件必须归属已登记模块，编辑 hook
也执行此检查；受保护分支推送会在审查豁免与回执判断前运行确定性检查。
审计还会因模块路径不存在而失败；同步会清理已删除的受控模块及其入向依赖边。
分支检查阻断本分支新增的不存在模块声明，并要求已建立层级/依赖治理的仓库为新模块填写非空职责。
收紧依赖或层级约束时，即使源码未改动，也会重新检查受影响模块的生产导入。
`guard review` 与 `guard check-push` 在调用审查模型或接受回执前，先对提交快照执行确定性检查；
受保护分支推送使用相同快照检查，无需临时 worktree。编辑 hook 忽略仓外路径并校验策略/配置编辑。
职责变化时，在同一次改动中同步配置和权威文档。
审查从被审查快照加载根 Agent 指令、`architecture_docs`、存在的 `ARCHITECTURE.md` /
`docs/architecture.md`、完整模块与层级图及涉及模块的边界文档，每份最多保留 24,000 个字符。
文档内容变化会使旧审查证据失效。

| 检查层 | 守护内容 |
| --- | --- |
| Python AST 检查 | 读函数或只读端点中误加写锁；同一执行路径无中间写入的重复 `await` 读取；循环或推导式内的单实体 N+1 异步读取。 |
| Swift 词法检查 | 同一函数作用域内的重复 `await` 读取。 |
| 声明式拓扑约束 | 层级方向、模块声明依赖、`forbidden_imports`、`exclusive_sql_owners`、`retired_tables` 与 `forbidden_patterns`。 |
| 历史技术债棘轮 | 结合变更行号与基线函数签名比对，未触及的历史违规不误报；触及 `retired_tables` 的文件必须实现引用数净减少。 |

### 命令与退出码

| 命令 | 用途 |
| --- | --- |
| `guard init` | 初始化策略清单与规则文档（`--preset core\|full`、`--with-hooks`、`--with-github-workflow`、`--integration-mode`、`--rules-dir`、`--manifest-file`）。 |
| `guard check` | 校验策略清单并对变更文件运行确定性拓扑检查（`--policy-only`、`--base`、`--file`、`--github-pr`、`--github-publish-mode`、`--json`）。 |
| `guard topology sync` / `check` / `audit` | 安全刷新模块清单、检查变更范围，或审计整个仓库。 |
| `guard distill` | 输出模块清单、工具链信号与代码样本，供 Agent 提炼项目专属架构规则。 |
| `guard review` / `guard review run` | 对已提交变更执行独立 Agent 架构审查（`--provider`、`--force`、`--note`、`--github-pr`、`--github-publish-mode`）。 |
| `guard check-push` | 校验当前 `HEAD` 是否具备有效 `GO` 审查回执或属于免审范围（普通文档或纯锁文件变更）。 |
| `guard review publish-github` | 从 JSON 输入发布可归因的 GitHub Check Run 或 PR 审查（`--pr`、`--input-json`、`--github-publish-mode`、`--dry-run`、`--json`）。 |
| `guard probe` | 探测并配置本机可用的审查 Agent CLI（`--priority-order`、`--provider-model`、`--reprobe`）。 |
| `guard hook edit-guard` | 供编码 Agent 挂载的编辑后置钩子（从标准输入 JSON 读取 `tool_input.file_path`）。 |
| `guard hook main-push-gate` | Git `pre-push` 门禁钩子，保护主分支在缺少有效回执时拒绝推送。 |

退出码：`0` 通过（`GO` 或免审范围），`2` 存在阻塞项或策略无效，`3` 检查器或审查提供者不可用。

## 开发与自举测试

`the-guard` 使用自身的核心预设规则与静态检查守护自身代码库：

```sh
uv run python -m unittest discover -s tests -v
uv run guard check --base origin/main
```

内部包结构与模块职责边界见 [src/the_guard/README.md](src/the_guard/README.md)，环境搭建与审查要求见[贡献指南](CONTRIBUTING.md)，私密漏洞报告见[安全政策](SECURITY.md)，版本历史见[变更日志](CHANGELOG.md)。

## 相关开源项目

`the-guard` 是 SenseBeing 面向 AI 原生研发团队开源工具集的组成部分：

| 项目 | 作用 |
| --- | --- |
| [the-pilot](https://github.com/sensebeing/the-pilot) | 面向 Orca 编码 Agent 的场景化 Turn Autopilot 与多 Agent 编排引擎。 |
| [the-dealer](https://github.com/sensebeing/the-dealer) | 同机多 Agent 派发与跨机、跨团队加密 P2P 任务协同节点。 |

如果 `the-guard` 对你们团队用 AI 写代码有帮助，欢迎在 GitHub 点一颗 Star，让更多团队看到它。

## 许可证

[MIT](LICENSE)
