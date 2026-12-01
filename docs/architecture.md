# CodeGuard v2 多 Agent 编排架构

## 核心设计思想

CodeGuard v2 在 LangGraph `StateGraph` 之上实现了 **中央编排 Agent（`orchestrator`）+ 专业子 Agent 协同 + 周期与结案 QA 审计 + 确定性分级门控 + 本地向量程序化记忆** 架构。

## 8 个核心 Agent 角色

1. **编排 Agent（`orchestrator`）**：中央调度核心。根据当前全局状态及上一个被调用 Agent 返回的结果（`last_agent_result`），选择性调度：
   - PR 信息提取 Agent（`call_pr_reader`）
   - 四个检查 Agent（`call_reviewers`：支持 `single` 单路、`subset` 子集或 `parallel_all` 四路并行）
   - 自动修复 Agent（`call_coder`）
   - 或在问题收敛/不可自动解决时决定结案（`finish`）。
2. **PR 信息提取 Agent（`pr_reader`）**：结构化提取 `PRBrief`，在确定性下限上做单调不降级的重要等级判定，并在 `bugfix` 模式下执行 base/head 复现验证，完成后将结果回传给 `orchestrator`。
3. **四个检查 Agent（`review_logic` / `review_security` / `review_architecture` / `review_tests`）**：各持最小权限只读工具箱与独立短期记忆 `ReviewerMemory`，支持单路或 4 路并行执行，经 `synthesize_findings` 完成 Grounding 校验、融合去重与 `FixDirective` 签发后将结果回传给 `orchestrator`。
4. **修复 Agent（`coder_agent`）**：在隔离工作区副本中受 `FixDirective` 约束修复阻塞项，支持 RAG 程序化记忆检索与 Docker 沙箱自测，修复后经 `verify_gate` 将验证结果一并回传给 `orchestrator`。
5. **QA Checker Agent（`qa_checker`）**：默认每 5 个调度轮次，以及每次编排 Agent 提出 `finish` 时触发。只审计上次审计后新增的决定、依据与执行结果。结案审计还检查 `finish` 的依据，即使没有新增调度。初审发现问题后，才补充已有历史追溯最早可确认的问题轮次和证据。
   - `none`（`pass`）：周期审计通过后回到编排器，结案审计通过后进入验证或生成报告；
   - `minor` / `major`（`revise`）：发现轻/中度编排错误，向 `orchestrator` 返回 `redirect_instructions` 要求其自我纠偏修复；
   - `critical`（`escalate`）：发现严重编排错误（死循环失控、越界篡改受保护路径、忽视高危阻断等），立即触发 `OrchestrationEscalationError`，中止自动编排并交由人工审核与修改 PR。

## 主流程拓扑

`prepare_context -> orchestrator <-> { pr_reader | dispatch_reviewers -> [4路/单路] -> synthesize_findings | coder_agent -> verify_gate }`
`（默认每 5 轮触发 qa_checker，pass/revise 回 orchestrator，escalate 进入人工处理）`

`finish -> qa_checker -> [verify_gate] -> summary_and_submit -> merge_gate -> [human_approval] -> merge -> persist_memory_and_finalize`

## 责任边界与安全红线

- **只读与写权严格隔离**：`orchestrator`、`pr_reader`、4 路 Reviewer 与 `qa_checker` 均无写文件与宿主机执行权；只有 `coder_agent` 在隔离工作区副本中拥有白名单写工具与 Docker 沙箱。
- **策略与测试完整不可篡改**：策略只认 `base` 分支；测试文件仅在明确授权下允许新增测试函数，严禁删除/跳过既有断言。
- **确定性门控不可被 LLM 推翻**：分级门控（`low=0`、`medium=1`、`critical=2` 且至少一名非作者）、轮次上限、周期与结案审计及 `critical` 升级熔断均由图路由和状态代码执行。
