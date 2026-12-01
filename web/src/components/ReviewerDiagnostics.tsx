import type { ReviewerRoleDiagnostic, ReviewerRoundDiagnostic } from "../types";
import { Pill, type Tone } from "./ui";

const TARGETED_REVIEWER_LABELS = new Map([
  ["review_logic", "逻辑审查"],
  ["review_security", "安全审查"],
  ["review_architecture", "项目规范"],
  ["review_tests", "测试审查"],
]);

const SELECTION_REASONS = new Map([
  ["required_code", "代码变更"],
  ["high_risk", "高风险"],
  ["insufficient_scope", "变更范围不明确"],
  ["rules", "适用的项目规则"],
  ["test_change", "测试文件变更"],
  ["test_guard", "测试防护触发"],
  ["coverage_gap", "覆盖缺口"],
  ["open_issue", "尚未解决的问题"],
  ["syntax_blocked", "语法错误阻塞"],
  ["not_applicable", "不适用"],
]);

const ROLE_STATUS: Record<NonNullable<ReviewerRoleDiagnostic["status"]>, { text: string; tone: Tone }> = {
  complete: { text: "已完成", tone: "ok" },
  incomplete: { text: "未完成", tone: "warn" },
  skipped: { text: "已跳过", tone: "muted" },
};

export function targetedReviewerLabel(role: string): string {
  return TARGETED_REVIEWER_LABELS.get(role) ?? role;
}

export function ReviewerStatus({ status, pending = "—" }: {
  status: ReviewerRoleDiagnostic["status"];
  pending?: string;
}) {
  const meta = status && ROLE_STATUS[status];
  return <Pill tone={meta?.tone}>{meta?.text ?? pending}</Pill>;
}

export function ReviewerDiagnostics({ rounds }: { rounds?: ReviewerRoundDiagnostic[] }) {
  const targetedRounds = rounds?.filter((round) => round.strategy === "targeted");
  if (!targetedRounds?.length) return null;

  return (
    <section className="card" aria-label="定向评审诊断">
      <div className="card-head">
        <h2>定向评审诊断</h2>
      </div>
      {targetedRounds.reverse().map((round, index) => (
        <details className="reviewer-round" key={round.round} open={index === 0}>
          <summary>
            <span className="reviewer-round-heading">
              <strong>第 {round.round} 轮</strong>
              {round.mode === "full" ? <span>全量范围</span> : null}
              {round.mode === "incremental" ? <span>增量范围</span> : null}
              {round.tree_hash ? <code title={round.tree_hash}>{round.tree_hash.slice(0, 12)}</code> : null}
              <span className="reviewer-round-counts">
                <span>独立根因 {round.unique_roots ?? "—"}</span>
                <span>重复 {round.duplicates ?? "—"}</span>
                <span>冗余 {round.redundant ?? "—"}</span>
              </span>
            </span>
          </summary>
          {round.roles && Object.keys(round.roles).length ? (
            <div className="table-wrap">
              <table className="table reviewer-role-table" aria-label={`第 ${round.round} 轮评审角色`}>
                <thead>
                  <tr>
                    <th scope="col">角色</th>
                    <th scope="col">状态</th>
                    <th scope="col">要求</th>
                    <th scope="col">选择原因</th>
                    <th scope="col">模型调用</th>
                    <th scope="col">输入 Token</th>
                    <th scope="col">输出 Token</th>
                  </tr>
                </thead>
                <tbody>
                  {Object.entries(round.roles).map(([role, diagnostic]) => (
                    <tr key={role}>
                      <td>{targetedReviewerLabel(role)}</td>
                      <td><ReviewerStatus status={diagnostic.status} /></td>
                      <td>{diagnostic.required === undefined ? "—" : diagnostic.required ? "必需" : "可选"}</td>
                      <td>{diagnostic.reason ? SELECTION_REASONS.get(diagnostic.reason) ?? "其他原因" : "—"}</td>
                      <td className="mono">{diagnostic.calls ?? "—"}</td>
                      <td className="mono">{diagnostic.input_tokens ?? "—"}</td>
                      <td className="mono">{diagnostic.output_tokens ?? "—"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : null}
        </details>
      ))}
    </section>
  );
}
