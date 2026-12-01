import assert from "node:assert/strict";
import { after, test } from "node:test";
import { fileURLToPath } from "node:url";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

const server = await createServer({
  root: fileURLToPath(new URL("../../", import.meta.url)),
  server: { middlewareMode: true, hmr: false },
  appType: "custom",
});
after(() => server.close());

const targetedRound = {
  round: 2,
  mode: "incremental",
  tree_hash: "abc",
  strategy: "targeted",
  roles: {
    review_logic: { status: "complete", reason: "required_code", required: true, calls: 1, input_tokens: 120, output_tokens: 30 },
    review_security: { status: "incomplete", reason: "high_risk", required: true, calls: 2, input_tokens: 250, output_tokens: 0 },
    review_architecture: { status: "skipped", reason: "not_applicable", required: false, calls: 0, input_tokens: 0, output_tokens: 0 },
    review_tests: { status: "skipped", reason: "private unchecked reason" },
  },
  unique_roots: 3,
  duplicates: 2,
  redundant: 1,
};

test("review diagnostics show each role's selection, completion and usage across rounds", async () => {
  const { ReviewerDiagnostics } = await server.ssrLoadModule("/src/components/ReviewerDiagnostics.tsx");
  const rounds = [{ ...targetedRound, round: 1, mode: "full" }, targetedRound];
  const html = renderToStaticMarkup(createElement(ReviewerDiagnostics, { rounds }));

  assert.match(html, /<details[^>]*open=""[^>]*>.*?第 2 轮/u);
  assert.match(html, /第 1 轮/u);
  assert.match(html, /项目规范/u);
  assert.match(html, /逻辑审查.*?已完成.*?必需.*?代码变更.*?>1<.*?>120<.*?>30</u);
  assert.match(html, /安全审查.*?未完成.*?高风险/u);
  assert.match(html, /项目规范.*?已跳过.*?可选.*?不适用.*?>0<.*?>0</u);
  assert.match(html, /独立根因 3.*?重复 2.*?冗余 1/u);
  assert.doesNotMatch(html, /private unchecked reason/u);
});

test("review diagnostics render no card for a snapshot without any round entries", async () => {
  const { ReviewerDiagnostics } = await server.ssrLoadModule("/src/components/ReviewerDiagnostics.tsx");
  const html = renderToStaticMarkup(createElement(ReviewerDiagnostics));

  assert.equal(html, "");
});

test("full-mode rounds stay out of targeted review diagnostics", async () => {
  const { ReviewerDiagnostics } = await server.ssrLoadModule("/src/components/ReviewerDiagnostics.tsx");
  const fullRound = { ...targetedRound, round: 1, strategy: "full" };
  const fullHtml = renderToStaticMarkup(createElement(ReviewerDiagnostics, { rounds: [fullRound] }));
  const mixedHtml = renderToStaticMarkup(createElement(ReviewerDiagnostics, { rounds: [fullRound, targetedRound] }));

  assert.equal(fullHtml, "");
  assert.match(mixedHtml, /第 2 轮/u);
  assert.doesNotMatch(mixedHtml, /第 1 轮/u);
});

test("a skipped targeted role never appears to pass and older full results retain their labels", async () => {
  const { NodeResult } = await server.ssrLoadModule("/src/components/NodeResult.tsx");
  const node = "review_architecture";
  const targetedHtml = renderToStaticMarkup(createElement(NodeResult, {
    node,
    values: { reviewer_strategy: "targeted", review_round: 2, reviewer_rounds: [targetedRound] },
  }));
  const fullHtml = renderToStaticMarkup(createElement(NodeResult, {
    node,
    values: { reviewer_outputs: { [node]: { summary: "历史摘要" } } },
  }));

  assert.match(targetedHtml, /项目规范.*?已跳过/u);
  assert.doesNotMatch(targetedHtml, /通过/u);
  assert.match(fullHtml, /review_architecture.*?通过.*?历史摘要/u);
  assert.doesNotMatch(fullHtml, /项目规范/u);
});

test("synthesized findings display cited rule and regression evidence as plain text", async () => {
  const { NodeResult } = await server.ssrLoadModule("/src/components/NodeResult.tsx");
  const finding = {
    id: "a",
    severity: "major",
    lifecycle: "open",
    message: "引用证据",
    rule_ref: { path: "AGENTS.md", line: 7, text: "<script>规则正文</script>" },
    regression_tests: [{ path: "tests/test_regression.py", line: 25, evidence: "验证空输入" }],
  };
  const html = renderToStaticMarkup(createElement(NodeResult, {
    node: "synthesize_findings",
    values: { reviewer_strategy: "targeted", findings: [finding] },
  }));

  assert.match(html, /规则出处.*?AGENTS\.md:7.*?&lt;script&gt;规则正文&lt;\/script&gt;/u);
  assert.match(html, /回归测试.*?tests\/test_regression\.py:25.*?验证空输入/u);
  assert.doesNotMatch(html, /<script>/u);
});

test("reviewer outputs omit rule references until synthesis validates them", async () => {
  const { NodeResult } = await server.ssrLoadModule("/src/components/NodeResult.tsx");
  const node = "review_architecture";
  const finding = {
    id: "raw",
    severity: "major",
    message: "待综合发现",
    rule_ref: { path: "AGENTS.md", line: 7, text: "未验证条款" },
  };
  const html = renderToStaticMarkup(createElement(NodeResult, {
    node,
    values: { reviewer_strategy: "targeted", reviewer_outputs: { [node]: { findings: [finding] } } },
  }));

  assert.match(html, /待综合发现/u);
  assert.doesNotMatch(html, /未验证条款/u);
});

test("QA results keep the earlier root cause visible after a later audit passes", async () => {
  const { NodeResult } = await server.ssrLoadModule("/src/components/NodeResult.tsx");
  const finalAudit = { verdict: "pass", finish_decision: { action: "finish" }, audited_rounds: [6] };
  const html = renderToStaticMarkup(createElement(NodeResult, {
    node: "qa_checker",
    values: {
      qa_report: finalAudit,
      qa_history: [
        { round: 5, root_cause: { round_no: 2, description: "遗漏测试审查", evidence: "第 2 轮仅选择逻辑审查" } },
        { round: 6, ...finalAudit },
      ],
    },
  }));

  assert.match(html, /结案决定与新增轮次/u);
  assert.match(html, /历史溯源.*?第 2 轮.*?遗漏测试审查.*?第 2 轮仅选择逻辑审查/u);
});
