/// <reference types="vite/client" />
import { useEffect, useMemo, useState } from "react";
import {
  Background, BaseEdge, Controls, MarkerType, Position, ReactFlow,
  type Edge, type EdgeProps, type Node,
} from "@xyflow/react";
import ELK, { type ElkNode } from "elkjs/lib/elk-api";
import workerUrl from "elkjs/lib/elk-worker.min.js?url";
import "@xyflow/react/dist/style.css";
import { formatClock, formatDuration } from "../hooks";
import type { RunStatus, WorkflowEdge, WorkflowTopology, WorkflowView } from "../types";

const nodeSize = { width: 154, height: 55 };

export const RUN_STATUS: Record<RunStatus, string> = {
  running: "进行中",
  completed: "已完成",
  paused: "等待审批",
  failed: "失败",
  incomplete: "未记录结束",
};

export const nodeLabel = (node: string, labels: Record<string, string>) =>
  node === "__start__" ? "开始" : node === "__end__" ? "结束" : labels[node] || node;

const edgeId = (edge: WorkflowEdge) => JSON.stringify([edge.source, edge.target, edge.conditional]);

function RoutedEdge({ id, data, sourceX, sourceY, targetX, targetY, markerEnd, style }: EdgeProps) {
  const path = typeof data?.path === "string" ? data.path : `M ${sourceX} ${sourceY} L ${targetX} ${targetY}`;
  return <BaseEdge id={id} path={path} markerEnd={markerEnd} style={style} />;
}

const edgeTypes = { routed: RoutedEdge };

function useLayout(graph: WorkflowTopology) {
  const key = JSON.stringify(graph);
  const [layout, setLayout] = useState<{
    key: string;
    points: Record<string, { x: number; y: number }>;
    paths: Record<string, string>;
  }>();
  const [error, setError] = useState(false);
  useEffect(() => {
    let mounted = true;
    setError(false);
    const graph: WorkflowTopology = JSON.parse(key);
    const elk = new ELK({ workerUrl });
    const input: ElkNode = {
      id: "codeguard",
      layoutOptions: {
        "elk.algorithm": "layered",
        "elk.direction": "RIGHT",
        "elk.edgeRouting": "ORTHOGONAL",
        "elk.spacing.nodeNode": "32",
        "elk.layered.spacing.nodeNodeBetweenLayers": "57",
        "elk.layered.feedbackEdges": "true",
      },
      children: graph.nodes.map((node) => ({ id: node.id, ...nodeSize })),
      edges: graph.edges.map((edge) => ({
        id: edgeId(edge), sources: [edge.source], targets: [edge.target],
      })),
    };
    elk.layout(input).then((result) => {
      if (!mounted) return;
      const points = Object.fromEntries(
        (result.children || []).map((node) => [node.id, { x: node.x ?? 0, y: node.y ?? 0 }]),
      );
      const paths = Object.fromEntries((result.edges || []).flatMap((edge) => {
        const path = (edge.sections || []).map(({ startPoint, bendPoints, endPoint }) =>
          [startPoint, ...(bendPoints || []), endPoint]
            .map((point, index) => `${index ? "L" : "M"} ${point.x} ${point.y}`)
            .join(" "),
        ).join(" ");
        return path ? [[edge.id, path]] : [];
      }));
      setLayout({ key, points, paths });
    }).catch(() => {
      if (mounted) setError(true);
    });
    return () => {
      mounted = false;
      elk.terminateWorker();
    };
  }, [key]);
  return { layout: layout?.key === key ? layout : undefined, error };
}

function Canvas({ graph, labels, runs, selected, onSelect }: {
  graph: WorkflowTopology;
  labels: Record<string, string>;
  runs: WorkflowView["runs"];
  selected: string;
  onSelect: (node: string) => void;
}) {
  const { layout, error } = useLayout(graph);
  const attempts = useMemo(() => runs.flatMap((run) => run.attempts.map((attempt) => ({
    ...attempt,
    status: attempt.status === "running" && run.status !== "running" ? "incomplete" as const : attempt.status,
    runId: run.run_id,
  }))), [runs]);
  const taken = new Set(runs.flatMap((run) => run.taken_edges.map(edgeId)));
  const nodes: Node[] = graph.nodes.map(({ id }) => {
    const matches = attempts.filter((attempt) => attempt.node === id);
    const last = matches[matches.length - 1];
    const visited = graph.edges.some((edge) => (id === "__end__" ? edge.target === id : edge.source === id)
      && taken.has(edgeId(edge)));
    const gate = id === "__start__" || id === "__end__";
    const status = last?.status ?? (gate && visited ? "completed" : "");
    return {
      id,
      position: layout?.points[id] || { x: 0, y: 0 },
      sourcePosition: Position.Right,
      targetPosition: Position.Left,
      ...nodeSize,
      // ELK uses fixed dimensions. Preserve them when a status or selection changes.
      measured: nodeSize,
      className: `workflow-node ${status}`,
      selected: selected === id,
      selectable: !gate,
      data: {
        label: <>
          <strong>{nodeLabel(id, labels)}</strong>
          <span>{status ? RUN_STATUS[status] : "未执行"}{matches.length > 1 ? ` · ${matches.length} 次` : ""}</span>
        </>,
      },
    };
  });
  const edges: Edge[] = graph.edges.map((edge) => {
    const id = edgeId(edge);
    const traversed = taken.has(id);
    const color = traversed ? "#35d6a4" : "#4b5870";
    return {
      id, source: edge.source, target: edge.target, type: "routed",
      data: { path: layout?.paths[id] },
      markerEnd: { type: MarkerType.ArrowClosed, color, width: 16, height: 16 },
      style: { stroke: color, strokeWidth: traversed ? 2 : 1, strokeDasharray: edge.conditional ? "5 4" : undefined },
      selectable: false,
    };
  });
  const selectedAttempts = attempts.filter((attempt) => attempt.node === selected);

  return <>
    {layout ? (
      <div className="workflow-canvas" aria-label="任务执行图">
        <ReactFlow
          nodes={nodes} edges={edges} edgeTypes={edgeTypes} fitView fitViewOptions={{ padding: 0.12, maxZoom: 1 }}
          colorMode="dark" minZoom={0.15} nodesDraggable={false} nodesConnectable={false}
          onNodeClick={(_, node) => { if (node.selectable) onSelect(node.id); }}
          onNodesChange={(changes) => {
            const selection = changes.find((change) => change.type === "select" && change.selected);
            if (selection?.type === "select") onSelect(selection.id);
          }}
        >
          <Background color="#283346" gap={24} />
          <Controls showInteractive={false} />
        </ReactFlow>
      </div>
    ) : <div className="workflow-placeholder">{error ? "无法布局工作流图，执行记录仍可查看。" : "正在布局工作流…"}</div>}
    {selectedAttempts.length ? (
      <div className="workflow-attempts" aria-label="节点执行记录">
        <strong>{nodeLabel(selected, labels)}</strong>
        {[...selectedAttempts].reverse().map((attempt) => (
          <span className={`workflow-attempt ${attempt.status}`} key={`${attempt.runId}:${attempt.task_id}`}>
            {formatClock(attempt.started_at)} · {RUN_STATUS[attempt.status]} · {formatDuration(attempt.duration_ms)}
          </span>
        ))}
      </div>
    ) : null}
  </>;
}

export default function WorkflowGraph({ view, runId, setRunId, labels, selected, onSelect }: {
  view: WorkflowView;
  runId: string;
  setRunId: (id: string) => void;
  labels: Record<string, string>;
  selected: string;
  onSelect: (node: string) => void;
}) {
  const latest = view.runs[view.runs.length - 1];
  const chosen = view.runs.find((run) => run.run_id === runId);
  const graph = view.graphs[(chosen || latest).version];
  const runs = chosen ? [chosen] : view.runs.filter((run) => run.version === latest.version);
  const linkRun = chosen || latest;
  return (
    <section className="card workflow-card">
      <div className="card-head workflow-header">
        <h2>执行工作流</h2>
        <span className="sub">{RUN_STATUS[linkRun.status]}</span>
        <span className="spacer" />
        <label className="journal-filter">
          执行批次
          <select aria-label="执行批次" value={runId} onChange={(event) => setRunId(event.target.value)}>
            <option value="">全部批次</option>
            {view.runs.map((run, index) => (
              <option key={run.run_id} value={run.run_id}>
                第 {index + 1} 次 · {run.trigger === "resume" ? "审批恢复" : "启动"} · {RUN_STATUS[run.status]}
              </option>
            ))}
          </select>
        </label>
        {linkRun.trace_url ? (
          <a className="btn btn-sm" href={linkRun.trace_url} target="_blank" rel="noreferrer">在 LangSmith 查看</a>
        ) : linkRun.trace_status ? (
          <span className="sub">{linkRun.trace_status === "pending" ? "正在上报 LangSmith" : "LangSmith 追踪不可用"}</span>
        ) : null}
      </div>
      {graph ? <Canvas key={(chosen || latest).version} {...{ graph, labels, runs, selected, onSelect }} /> : null}
    </section>
  );
}
