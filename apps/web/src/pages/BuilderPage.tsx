import { Ban, ChevronDown, Plus } from "lucide-react";
import { Alert, Button, Dropdown, Popconfirm, Splitter, Tooltip, Typography } from "antd";
import { useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { modelingApi } from "../api/client";
import type { Capabilities, SessionMode } from "../api/types";
import { useWorkspaceContext } from "../hooks/useWorkspaceContext";
import { useWorkspacePermissions } from "../hooks/useWorkspacePermissions";
import type { AgentConversationElement, CompleteDetail, ErrorDetail, RunChangeDetail } from "../types/agent-conversation";
import { PageBody, PageHeader, Panel, PanelToolbar, SectionTitle } from "../components/layout";
import { ModelResults } from "../components/ModelResults";
import { BuilderConversationEmpty } from "../components/BuilderConversationEmpty";
import { SessionPicker } from "../components/SessionPicker";
import { useModeling } from "../hooks/useModeling";
import { useProposals } from "../hooks/useProposals";
import { usePageTab } from "../hooks/usePageTab";
import { useErrorMessage } from "../hooks/useErrorMessage";
import { createOntoFoundryConversationTransport } from "../lib/agentConversation";

// Bridge the SDK's public custom properties to existing design tokens.
const CONVERSATION = [
  "block h-full min-h-0 min-w-0 w-full flex-1 overflow-hidden",
  "[--dac-font-family:var(--font-body)] [--dac-font-size:var(--text-sm)] [--dac-text-color:var(--color-ink)] [--dac-text-muted:var(--color-muted)]",
  "[--dac-content-max-width:100%] [--dac-content-padding-inline:var(--builder-conversation-padding)] [--dac-content-padding-block:var(--space-xl)] [--dac-message-gap:var(--space-lg)]",
  "[--dac-primary:var(--color-accent)] [--dac-primary-dark:var(--color-accent-hover)] [--dac-primary-hover:var(--color-accent-hover)] [--dac-primary-color:var(--color-accent)] [--dac-accent:var(--color-accent)] [--dac-user-bubble-bg:var(--color-accent-soft)]",
  "[--dac-user-bubble-color:var(--color-ink-2)] [--dac-bubble-radius:var(--radius-md)] [--dac-input-radius:var(--radius-sm)] [--dac-button-radius:var(--radius-sm)]",
  "[&::part(run-detail)]:hidden [&::part(root)]:justify-start [&::part(messages)]:flex-1 [&::part(messages)]:overflow-auto",
].join(" ");

// DataAgent's permission modes exposed in modeling, sent as `settings.permission_mode`.
const PERMISSION_MODES = [
  { value: "plan", label: "计划", desc: "先给出计划，确认后再写入" },
  { value: "acceptEdits", label: "自动写入", desc: "直接写入草稿，无需逐条确认" },
];
const SETTLED_RUN = ["finished", "failed", "cancelled", "suspended"];
const SETTLED_RESULTS = ["done", "failed_permanent"];

const MODES: Record<SessionMode, { label: string; note: string }> = {
  model: { label: "建模模式", note: "构建和完善本体模型" },
  chat: { label: "日常模式", note: "基于本体模型提问" },
};
const MODE_ITEMS = (Object.keys(MODES) as SessionMode[]).map((key) => ({
  key,
  label: (
    <span className="flex flex-col">
      <span>{MODES[key].label}</span>
      <span className="text-xs text-muted">{MODES[key].note}</span>
    </span>
  ),
}));

const RESULTS_WIDTH_KEY = "ontofoundry.builder.results.width";

// Split limits come only from tokens.css. Without the stylesheet (unit tests)
// there is no layout to fit, so nothing is clamped.
type SplitLayout = {
  conversationMin: number;
  resultsMin: number;
  resultsDefault: number;
  resultsMaxRatio: number;
  bar: number;
};

function readSplitLayout(): SplitLayout | null {
  if (typeof document === "undefined") return null;
  const style = getComputedStyle(document.documentElement);
  const px = (name: string) => {
    const value = Number.parseFloat(style.getPropertyValue(name));
    return Number.isFinite(value) && value > 0 ? value : null;
  };
  const max = style.getPropertyValue("--builder-results-max-width").trim();
  const ratio = max.endsWith("%") ? Number.parseFloat(max) / 100 : NaN;
  const layout = {
    conversationMin: px("--builder-conversation-min-width"),
    resultsMin: px("--builder-results-min-width"),
    resultsDefault: px("--builder-results-default-width"),
    resultsMaxRatio: Number.isFinite(ratio) && ratio > 0 && ratio <= 1 ? ratio : null,
    // The splitter bar keeps the canvas gap (styles/index.css).
    bar: px("--space-md"),
  };
  return Object.values(layout).every((value) => value !== null) ? (layout as SplitLayout) : null;
}

/** The largest results width the measured area allows, keeping the conversation at its minimum. */
function resultsMax(layout: SplitLayout, area: number): number {
  const panels = area - layout.bar;
  return Math.max(
    layout.resultsMin,
    Math.floor(Math.min(area * layout.resultsMaxRatio, panels - layout.conversationMin)),
  );
}

function storedResultsWidth(): number | null {
  try {
    const parsed = Number.parseFloat(localStorage.getItem(RESULTS_WIDTH_KEY) ?? "");
    return Number.isFinite(parsed) ? Math.round(parsed) : null;
  } catch {
    return null;
  }
}

/**
 * Conversation beside the results column. The width lives here, so dragging
 * re-renders only this component: the two columns arrive as elements made by
 * the page and React skips them while only the width changes.
 */
function BuilderSplit({ conversation, results }: { conversation: ReactNode; results: ReactNode }) {
  const splitLayout = useMemo(readSplitLayout, []);
  // The user's preferred width; what is shown is clamped to the measured area.
  const [resultsWidth, setResultsWidth] = useState(storedResultsWidth);
  const splitAreaRef = useRef<HTMLDivElement>(null);
  const [splitAreaWidth, setSplitAreaWidth] = useState(0);
  useEffect(() => {
    const el = splitAreaRef.current;
    if (!el) return;
    const measure = (width: number) => width > 0 && setSplitAreaWidth(width);
    measure(el.getBoundingClientRect().width);
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver((entries) => measure(entries[0]?.contentRect.width ?? 0));
    observer.observe(el);
    return () => observer.disconnect();
  }, []);
  const resultsLimit = splitLayout && splitAreaWidth > 0 ? resultsMax(splitLayout, splitAreaWidth) : undefined;
  // Until the area is measured a stored width cannot be trusted (it may come
  // from a wider screen), so the default is used.
  const effectiveResultsWidth = !splitLayout
    ? (resultsWidth ?? undefined)
    : resultsLimit === undefined
      ? splitLayout.resultsDefault
      : Math.min(
          // A stored width below the minimum is not a valid choice: use the default.
          resultsWidth !== null && resultsWidth >= splitLayout.resultsMin ? resultsWidth : splitLayout.resultsDefault,
          resultsLimit,
        );

  return (
    <div ref={splitAreaRef} className="flex min-h-0 min-w-0 flex-1">
      <Splitter
        className="builder-splitter"
        onResize={([, next]) => {
          if (typeof next === "number" && Number.isFinite(next)) setResultsWidth(Math.round(next));
        }}
        onResizeEnd={([, next]) => {
          if (typeof next !== "number" || !Number.isFinite(next)) return;
          try {
            localStorage.setItem(RESULTS_WIDTH_KEY, String(Math.round(next)));
          } catch {
            // Ignore storage write failures in private mode or constrained quotas.
          }
        }}
      >
        <Splitter.Panel min={splitLayout?.conversationMin} className="flex min-h-0 min-w-0 flex-col">
          {conversation}
        </Splitter.Panel>
        {results && (
          <Splitter.Panel
            size={effectiveResultsWidth}
            min={splitLayout?.resultsMin}
            max={resultsLimit}
            className="flex min-h-0 min-w-0 flex-col"
          >
            {results}
          </Splitter.Panel>
        )}
      </Splitter>
    </div>
  );
}

export function BuilderPage() {
  const { workspace, user } = useWorkspaceContext();
  const { canEdit } = useWorkspacePermissions();
  const model = useModeling(workspace.id, true, true);
  const { session, sessionId, setSession, error, setError } = model;
  useErrorMessage(error);
  const [capabilities, setCapabilities] = useState<Capabilities | null>(null);
  const [busy, setBusy] = useState(false);
  // A session's mode is fixed once its conversation starts; before a session
  // exists, the choice is held here and used to create it.
  const [newMode, setNewMode] = useState<SessionMode>("model");
  const mode: SessionMode = session?.mode ?? newMode;
  const modeLocked = !!session?.dataagent_topic_id;
  const [composerDraft, setComposerDraft] = useState("");
  const conversation = useRef<AgentConversationElement>(null);
  usePageTab({
    title: session ? `构建 · ${session.title}` : undefined,
    dirty: !!composerDraft.trim(),
    busy,
  });
  // Run state comes from the element, not from a status column the page
  // polls. It knows first, and it covers the parked states — waiting_input is
  // still a live run, and treating it as idle would unlock editing mid-run.
  const [running, setRunning] = useState(false);
  const wasRunning = useRef(false);
  // A modeling run's proposals are settled when the session is next read, a
  // few seconds after the conversation ends. Until that read lands, the
  // results column keeps saying proposals are on their way.
  const [settling, setSettling] = useState(false);
  const prevSessionId = useRef<string | null>(sessionId);
  useEffect(() => {
    const previous = prevSessionId.current;
    prevSessionId.current = sessionId;
    // Switching away from an existing session resets live-run flags; a blank
    // view gaining its id on first send keeps the active run state intact.
    if (previous !== null && previous !== sessionId) {
      setRunning(false);
      wasRunning.current = false;
      setSettling(false);
    }
  }, [sessionId]);
  const proposals = useProposals(session, setSession, model.reload);
  const reloadProposals = proposals.reload;
  const reloadModel = model.reload;
  // Whether the latest modeling run's result is still on its way, from the
  // session itself so a page refresh shows it too.
  // Same rule as the server's session gate: a finished modeling run whose
  // result is neither stored nor failed for good.
  const resultUnsettled = mode === "model" && session?.task_status === "finished" && !!session.dataagent_task_id && !SETTLED_RESULTS.includes(session.result_state ?? "");
  const resultPending = mode === "model" && (settling || resultUnsettled);
  useEffect(() => {
    if (!resultPending) return;
    const settled = !!session && SETTLED_RUN.includes(session.task_status) && !resultUnsettled;
    if (settled || error) {
      setSettling(false);
      return;
    }
    // Still being turned into proposals: look again shortly.
    const timer = window.setTimeout(reloadModel, 3000);
    return () => window.clearTimeout(timer);
  }, [resultPending, resultUnsettled, session, error, reloadModel]);
  useEffect(() => {
    modelingApi.capabilities(workspace.id)
      .then((c) => setCapabilities(c))
      .catch((e: Error) => setError(e.message));
  }, [workspace.id, setError]);
  const act = async (fn: () => Promise<void>) => {
    setError("");
    setBusy(true);
    try {
      await fn();
    } catch (e) {
      setError(e instanceof Error ? e.message : "操作失败");
    } finally {
      setBusy(false);
    }
  };
  const changeMode = (next: SessionMode) => {
    setNewMode(next);
    if (session && session.mode !== next)
      void act(async () => setSession(await modelingApi.updateSettings(session, { mode: next })));
  };
  // Sending waits for DataAgent to be configured, the previous run and its
  // result, and pending page actions. The SDK itself requires some text.
  // Pending proposals do not block a run: the agent sees them and revises them (AI-08).
  // A DataAgent conversation belongs to its creator; other members read it.
  const notCreator = !!session && !!user && session.created_by !== user.id;
  const blocked = !canEdit || notCreator || !capabilities?.agent_configured || running || resultPending || busy;
  // Why sending is refused, shown above the input. A live run needs no note:
  // the composer shows its stop button.
  const blockedReason = !canEdit ? ""
    : notCreator ? "只有会话创建人可以在此会话中发消息，请新建自己的会话"
    : running ? ""
    : capabilities && !capabilities.agent_configured ? "DataAgent 建模服务未配置，请联系部署管理员"
    : resultPending ? "上一轮结果还在处理，请稍候"
    : busy ? "操作处理中" : "";
  const sendState = useRef({ mode, blocked });
  useLayoutEffect(() => {
    sendState.current = { mode, blocked };
  });

  // The element owns the network; the page only reacts to what it reports.
  useEffect(() => {
    const el = conversation.current;
    if (!el) return;

    const onDraft = (event: Event) => setComposerDraft((event as CustomEvent<{ value: string }>).detail.value);

    const onRun = (event: Event) => {
      const { status } = (event as CustomEvent<RunChangeDetail>).detail;
      const active = ["queued", "running", "waiting_input", "waiting_permission"].includes(status);
      setRunning(active);
      // The BFF bumps the session revision when it accepts a run. Without
      // resyncing, every later save and publish would carry a stale
      // revision and be rejected. Once per run start is enough: the element
      // reports run changes repeatedly while a run is live.
      if (active && !wasRunning.current) reloadModel();
      wasRunning.current = active;
    };

    const onComplete = (event: Event) => {
      setRunning(false);
      wasRunning.current = false;
      if (sendState.current.mode === "model") setSettling(true);
      // Reload on any terminal state: a modeling result is stored (a new
      // proposal batch, or a replaced draft for a legacy run) before
      // completion is reported.
      reloadModel();
      reloadProposals();
      const { metadata } = (event as CustomEvent<CompleteDetail>).detail;
      if (metadata?.mode === "model") setError("");
    };

    const onError = (event: Event) => {
      const { message, hint } = (event as CustomEvent<ErrorDetail>).detail;
      setError(hint ? `${message}（${hint}）` : message);
      // POST /messages claims the run and advances the revision before any
      // remote call. Even a reported transport/configuration failure can
      // therefore leave this page's session snapshot one revision behind.
      reloadModel();
    };

    el.addEventListener("dataagent-run-change", onRun);
    el.addEventListener("dataagent-draft-change", onDraft);
    el.addEventListener("dataagent-complete", onComplete);
    el.addEventListener("dataagent-error", onError);
    return () => {
      el.removeEventListener("dataagent-run-change", onRun);
      el.removeEventListener("dataagent-draft-change", onDraft);
      el.removeEventListener("dataagent-complete", onComplete);
      el.removeEventListener("dataagent-error", onError);
    };
  }, [reloadModel, setError, reloadProposals]);

  // A session that does not exist yet is created on first send, so opening the
  // page never mints an empty conversation.
  // `model` is a new object on every render. Every property assigned to the
  // element makes it re-render its whole conversation, so assign each one only
  // when its value really changes and read the latest `ensure` through a ref.
  const ensure = useRef(model.ensure);
  useLayoutEffect(() => {
    ensure.current = model.ensure;
  });
  useLayoutEffect(() => {
    const el = conversation.current;
    if (!el) return;

    // Functions are custom-element DOM properties, never JSX attributes.
    // Install the factory before the conversation key: useEndpoint builds a
    // transport when endpoint changes and intentionally does not rebuild one
    // merely because a late factory assignment arrived.
    el.transportFactory = (endpoint) => {
      const transport = createOntoFoundryConversationTransport(endpoint);
      return {
        ...transport,
        // Messages are sent as typed; the session's mode travels with each.
        sendMessage: (input) => transport.sendMessage({ ...input, metadata: { ...input.metadata, mode: sendState.current.mode } }),
      };
    };
    el.beforeSend = () => !sendState.current.blocked;
    // A modeling run's deliverable is the draft, which the results panel to the
    // right already renders. The raw JSON behind it is not something to hand
    // the user as a file.
    el.showAttachments = false;
    el.endpointResolver = async () => `/api/v1/workspaces/${workspace.id}/sessions/${(await ensure.current(sendState.current.mode)).id}/agent-conversation`;
  }, [workspace.id]);
  // Modeling offers two permission modes (plan / acceptEdits), defaulting to
  // plan. Daily mode only asks questions, so it has no picker.
  // The SDK resets the picker whenever the config is reassigned, so it is
  // assigned only when the mode or the shown session changes. The id a new
  // session gains on its first send is the same session: the user's pick stays.
  const composer = useRef<{ mode?: SessionMode; id: string | null }>({ id: null });
  const sessionKey = session?.id ?? null;
  const executed = !!session?.dataagent_topic_id;
  useLayoutEffect(() => {
    const el = conversation.current;
    if (!el) return;
    const shown = composer.current;
    const created = shown.mode !== undefined && shown.id === null && sessionKey !== null && !executed;
    const changed = shown.mode !== mode || (shown.id !== sessionKey && !created);
    composer.current = { mode, id: sessionKey };
    if (!changed) return;
    el.composerConfig = mode === "model"
      ? { permissionModes: PERMISSION_MODES, permissionMode: "plan" }
      : {};
    // `executed` is read only when the session changes; a later change must not
    // reassign the config.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mode, sessionKey]);
  useLayoutEffect(() => {
    const el = conversation.current;
    if (!el) return;
    el.endpoint = sessionId ? `/api/v1/workspaces/${workspace.id}/sessions/${sessionId}/agent-conversation` : "";
  }, [sessionId, workspace.id]);

  return (
    <div className="flex h-full min-h-0 min-w-0 flex-col bg-canvas">
      <PageHeader
        title="本体构建"
        note={session ? "最近保存: " + new Date(session.updated_at).toLocaleString("zh-CN", { hour12: false }) : "尚未开始"}
      />
      <PageBody>
        <div className="flex min-h-0 flex-1 gap-4">
          <BuilderSplit
            conversation={
                <Panel fill className="min-w-0">
                  <PanelToolbar extra={<>
                    <SessionPicker session={session} sessionId={sessionId} sessions={model.sessions} onSelect={model.select} presentation="dialog" disabled={busy} />
                    {canEdit && (
                      <>
                        <Tooltip title="新建会话">
                          <Button size="small" type="text" aria-label="新建会话" icon={<Plus size={15} />} disabled={busy}
                            onClick={() => model.clear()} />
                        </Tooltip>
                        {session && !session.abandoned_at && (
                          <Popconfirm
                            title="放弃这个会话？"
                            description={`将丢弃本会话 ${session.draft.material_objects.filter((o) => o.state === "staged").length + session.draft.material_links.filter((l) => l.state === "staged").length} 条待发布实例；已发布的本体和已生效的实例不受影响。放弃后不能再在本会话中建模或发布。`}
                            okText="放弃会话"
                            okButtonProps={{ danger: true }}
                            cancelText="取消"
                            onConfirm={() => act(async () => {
                              await modelingApi.abandon(session);
                              setSession(await modelingApi.get(session.workspace_id, session.id));
                            })}
                          >
                            <Tooltip title="放弃会话">
                              <Button size="small" type="text" aria-label="放弃会话" icon={<Ban size={15} />} disabled={busy || running} />
                            </Tooltip>
                          </Popconfirm>
                        )}
                      </>
                    )}
                  </>}>
                    {!canEdit ? (
                      <Typography.Text type="secondary" className="text-xs whitespace-nowrap">{MODES[mode].label} · 只读</Typography.Text>
                    ) : modeLocked ? (
                      <Typography.Text type="secondary" className="text-xs whitespace-nowrap" role="status">{MODES[mode].label} · 模式已固定</Typography.Text>
                    ) : (
                      <Dropdown trigger={["click"]} disabled={busy}
                        menu={{ selectable: true, selectedKeys: [mode], items: MODE_ITEMS, onClick: ({ key }) => changeMode(key as SessionMode) }}>
                        <Button size="small" type="text" aria-label="选择会话模式" icon={<ChevronDown size={14} />} iconPosition="end" disabled={busy}>
                          {MODES[mode].label}
                        </Button>
                      </Dropdown>
                    )}
                    <SectionTitle title={<span className="block max-w-40 truncate" title={session?.title}>{session?.title ?? (mode === "model" ? "建模对话" : "日常对话")}</span>} />
                  </PanelToolbar>
                  {session?.abandoned_at && (
                    <Alert type="warning" showIcon banner message="本会话已放弃，待发布实例已丢弃，不能继续建模或发布。请新建会话。" />
                  )}
                  {/* The endpoint is derived from sessionId, never from `session`.
                    That object is null while a session loads, and an endpoint that
                    momentarily goes empty reads as a conversation switch — the
                    element would clear itself and reload for no reason. */}
                  <dataagent-conversation ref={conversation} disabled={!canEdit || notCreator || !!session?.abandoned_at} placeholder={!canEdit ? "只读模式下不可发送消息" : notCreator ? "只有会话创建人可以在此会话中发消息" : mode === "model" ? "描述你希望构建或调整的本体…" : "输入你想了解的本体问题…"} className={CONVERSATION}>
                    <BuilderConversationEmpty mode={mode} />
                    {blockedReason && (
                      <div slot="composer-overlay" className="px-1 pb-1">
                        <Typography.Text type="secondary" className="text-xs" role="status">{blockedReason}</Typography.Text>
                      </div>
                    )}
                  </dataagent-conversation>
                </Panel>
            }
            results={mode === "model"
              ? <ModelResults session={session} proposals={proposals} running={running || resultPending} loading={!!sessionId && !session} busy={busy} canEdit={canEdit} />
              : null}
          />
        </div>
      </PageBody>
    </div>
  );
}
