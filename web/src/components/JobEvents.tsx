import { useEffect, useRef, useState } from "react";
import { api } from "../api";
import { errorText, formatClock, formatDuration } from "../hooks";
import type { JobEvent, JobEventPage } from "../types";
import { Alert, Empty, Spinner } from "./ui";

const MODEL_NODES = new Set([
  "orchestrator", "pr_reader", "review_logic", "review_security", "review_architecture", "review_tests",
  "coder_agent", "qa_checker", "summary_and_submit",
]);

const KINDS: Record<string, string> = {
  run_started: "任务启动", run_resumed: "审批恢复", run_paused: "等待审批",
  run_completed: "任务完成", run_failed: "任务失败", node_started: "节点开始",
  node_completed: "节点完成", node_failed: "节点失败", node_paused: "节点暂停",
  edge_taken: "执行转移",
};

function mergeEvents(previous: JobEvent[], next: JobEvent[]) {
  const byId = new Map(previous.map((event) => [event.id, event]));
  next.forEach((event) => byId.set(event.id, event));
  return [...byId.values()].sort((a, b) => b.id - a.id);
}

function EventSummary({ event, labels }: { event: JobEvent; labels: Record<string, string> }) {
  const { data } = event;
  const usageUnknown = event.kind === "node_completed" && MODEL_NODES.has(event.node || "") && !data.models?.length;
  const hasDetails = Boolean(data.models?.length || data.tools?.length || data.sandbox_status);
  const name = (id: string) => labels[id] || (id === "__start__" ? "开始" : id === "__end__" ? "结束" : id);
  const fallback = data.source && data.target ? `${name(data.source)} → ${name(data.target)}` : "—";
  if (!hasDetails) {
    const detail = data.error_category || (data.duration_ms !== undefined ? formatDuration(data.duration_ms) : fallback);
    return <>{detail}{usageUnknown ? " · Token 未知" : ""}</>;
  }
  return (
    <details>
      <summary>
        {formatDuration(data.duration_ms)}
        {data.models?.length ? ` · 模型 ×${data.models.length}` : usageUnknown ? " · Token 未知" : ""}
        {data.tools?.length ? ` · 工具 ×${data.tools.length}` : ""}
        {data.sandbox_status ? ` · 沙箱 ${data.sandbox_status}` : ""}
      </summary>
      <ul className="journal-event-metrics">
        {data.models?.map((model, index) => (
          <li key={`model-${index}`}>{model.model} · 输入 {model.input_tokens ?? "未知"} / 输出 {model.output_tokens ?? "未知"} Token</li>
        ))}
        {data.tools?.map((tool, index) => (
          <li key={`tool-${index}`}>{tool.tool} · {tool.status} · {formatDuration(tool.duration_ms)}</li>
        ))}
      </ul>
    </details>
  );
}

function LogRows({ jobId, live, node, level, runId, labels, onActivity }: {
  jobId: string;
  live: boolean;
  node: string;
  level: string;
  runId: string;
  labels: Record<string, string>;
  onActivity: (event: JobEvent) => void;
}) {
  const [page, setPage] = useState<JobEventPage>();
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);
  const [loadingMore, setLoadingMore] = useState(false);
  const [status, setStatus] = useState("");
  const activity = useRef(onActivity);
  activity.current = onActivity;
  const cursor = useRef<number | null>(null);
  const listening = useRef(false);

  useEffect(() => {
    let mounted = true;
    let source: EventSource | undefined;
    let retryTimer: number | undefined;
    const listen = (after: number) => {
      if (!live && !listening.current) return;
      listening.current = true;
      setStatus("正在连接");
      source = new EventSource(`/api/jobs/${encodeURIComponent(jobId)}/events/stream?after=${after}`);
      source.onopen = () => setStatus("实时");
      source.onerror = () => {
        setStatus("正在重连");
        if (source?.readyState === EventSource.CLOSED) {
          retryTimer = window.setTimeout(() => listen(cursor.current ?? after), 2000);
        }
      };
      source.addEventListener("stream_end", () => {
        source?.close();
        listening.current = false;
        setStatus("");
      });
      source.addEventListener("job_event", (message: MessageEvent<string>) => {
        const event: JobEvent = JSON.parse(message.data);
        cursor.current = event.id;
        activity.current(event);
        if ((!node || node === event.node) && (!level || level === event.level) && (!runId || runId === event.run_id)) {
          setPage((current) => current && {
            ...current, availability: "recorded", events: mergeEvents(current.events, [event]),
          });
        }
      });
    };

    if (cursor.current !== null) {
      listen(cursor.current);
    } else {
      api.jobEvents(jobId, { node, level, runId }).then((data) => {
        if (!mounted) return;
        cursor.current = data.high_watermark;
        setPage(data);
        listen(data.high_watermark);
      }).catch((err) => {
        if (mounted) setError(errorText(err));
      });
    }
    return () => {
      mounted = false;
      source?.close();
      window.clearTimeout(retryTimer);
    };
  }, [jobId, node, level, runId, live, retry]);

  const loadOlder = async () => {
    if (!page?.next_before) return;
    setLoadingMore(true);
    setError("");
    try {
      const older = await api.jobEvents(jobId, { node, level, runId }, page.next_before);
      setPage((current) => ({
        ...older, events: mergeEvents(current?.events || [], older.events),
      }));
    } catch (err) {
      setError(errorText(err));
    } finally {
      setLoadingMore(false);
    }
  };

  return (
    <div className="journal-log">
      {status && live ? <div className="journal-connection" role="status">{status}</div> : null}
      {error ? <Alert tone="error">{error} <button className="btn btn-sm" onClick={() => {
        cursor.current = null;
        setError("");
        setRetry((value) => value + 1);
      }}>重试</button></Alert> : null}
      {!page && !error ? <div className="journal-connection"><Spinner label="正在读取执行日志" /></div> : null}
      {page && !page.events.length ? (
        <Empty title={page.availability === "history_only" ? "暂无持久化执行日志" : "没有符合条件的日志"} />
      ) : null}
      {page?.events.length ? (
        <div className="journal-table">
          <table>
            <thead><tr><th>时间</th><th>事件</th><th>节点</th><th>详情</th></tr></thead>
            <tbody>
              {page.events.map((event) => (
                <tr key={event.id} className={event.level === "error" ? "journal-error" : undefined}>
                  <td className="mono">{formatClock(event.at)}</td>
                  <td>{KINDS[event.kind] || event.kind}</td>
                  <td>{event.node ? labels[event.node] || event.node : "—"}</td>
                  <td><EventSummary event={event} labels={labels} /></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}
      {page?.next_before ? (
        <div className="journal-more">
          <button className="btn btn-sm" onClick={loadOlder} disabled={loadingMore}>
            {loadingMore ? "正在加载…" : "加载更早的日志"}
          </button>
        </div>
      ) : null}
    </div>
  );
}

export function JobEvents({ jobId, node, onNode, live, labels, runId, nodes, onActivity }: {
  jobId: string;
  node: string;
  onNode: (node: string) => void;
  live: boolean;
  labels: Record<string, string>;
  runId: string;
  nodes: string[];
  onActivity: (event: JobEvent) => void;
}) {
  const [level, setLevel] = useState("");
  return (
    <section className="card">
      <div className="card-head workflow-header">
        <h2>执行日志</h2>
        <span className="spacer" />
        <label className="journal-filter">
          节点
          <select aria-label="节点" value={node} onChange={(event) => onNode(event.target.value)}>
            <option value="">全部节点</option>
            {nodes.map((id) => <option key={id} value={id}>{labels[id] || id}</option>)}
          </select>
        </label>
        <label className="journal-filter">
          级别
          <select aria-label="级别" value={level} onChange={(event) => setLevel(event.target.value)}>
            <option value="">全部级别</option>
            <option value="info">信息</option>
            <option value="error">错误</option>
          </select>
        </label>
      </div>
      <LogRows key={JSON.stringify([jobId, node, level, runId])}
        {...{ jobId, live, node, level, runId, labels, onActivity }} />
    </section>
  );
}
