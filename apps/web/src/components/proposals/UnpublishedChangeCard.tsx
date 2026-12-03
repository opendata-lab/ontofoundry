import { Button, Popover, Tag, Tooltip, Typography } from "antd";
import { FileText, RotateCcw } from "lucide-react";
import type { DraftIssue, EvidenceView, ImportProvenance, UnpublishedChange } from "../../api/types";
import type { UndoItemError } from "../../hooks/useUnpublishedChanges";
import { ActionDefinitionTag } from "../elements/ActionPanel";
import { StatusMark } from "../layout";
import { fieldLabel, UNPUBLISHED_ACTION } from "./elementMeta";
import { ReviewEvidence } from "./EvidencePopover";
import { formatChangeActor, reviewKindName, unpublishedFieldChanges, valueText } from "./reviewMeta";

const { Text } = Typography;

function provenanceSummary(entries: ImportProvenance[]): string {
  const first = entries[0];
  if (!first) return "";
  const lines =
    first.line_start != null
      ? first.line_end != null && first.line_end !== first.line_start
        ? `第 ${first.line_start}–${first.line_end} 行`
        : `第 ${first.line_start} 行`
      : first.source_path || first.json_pointer || "";
  return lines ? `导入出处：${lines}` : `导入出处 ${entries.length} 处`;
}

export function UnpublishedChangeCard({
  item,
  technical,
  evidence,
  provenance = [],
  issues,
  error,
  busy,
  undoing,
  canEdit = true,
  onOpen,
  onUndo,
  onFocusBlocker,
}: {
  item: UnpublishedChange;
  technical: string;
  evidence: EvidenceView[];
  provenance?: ImportProvenance[];
  issues: DraftIssue[];
  error?: UndoItemError;
  busy: boolean;
  undoing: boolean;
  canEdit?: boolean;
  onOpen: (item: UnpublishedChange) => void;
  onUndo: (item: UnpublishedChange) => void;
  onFocusBlocker?: (targetId: string) => void;
}) {
  const changes = unpublishedFieldChanges(item);
  const first = changes.find((entry) => entry.path === "display_name" || entry.path === "name") ?? changes[0];
  const before = first ? valueText(first.before) : "无字段变化";
  const after = first ? valueText(first.after) : "补充证据";
  const actor = formatChangeActor(item);
  const dependents = item.dependent_event_ids.length;
  const canUndo = canEdit && Boolean(item.undo_event_id);

  return (
    <article
      tabIndex={0}
      data-row={item.target_id}
      aria-label={`${reviewKindName(item.target_kind)} ${item.display_name}，${UNPUBLISHED_ACTION[item.action]}${actor ? `，${actor}` : ""}。按 Enter 查看详情`}
      className="flex cursor-pointer items-start gap-2 border-b border-rule-soft px-4 py-2 outline-none hover:bg-surface-soft focus-visible:bg-accent-soft"
      onClick={(event) => {
        if (!(event.target as HTMLElement).closest("button,input,label,.ant-popover")) onOpen(item);
      }}
      onKeyDown={(event) => {
        if (event.target === event.currentTarget && event.key === "Enter") {
          event.preventDefault();
          onOpen(item);
        }
      }}
    >
      <div className="flex min-w-0 flex-1 flex-col gap-1">
        <div className="flex min-w-0 flex-wrap items-center gap-1">
          <Tag className="m-0">{reviewKindName(item.target_kind)}</Tag>
          {item.target_kind === "action" && <ActionDefinitionTag />}
          <span className="truncate text-sm font-medium text-ink" title={item.display_name}>
            {item.display_name}
          </span>
          {technical && technical !== item.display_name && (
            <code className="truncate text-xs text-muted" title={technical}>
              {technical}
            </code>
          )}
          <Tag className="m-0">{UNPUBLISHED_ACTION[item.action]}</Tag>
          {actor && (
            <Text type="secondary" className="text-xs">
              {actor}
            </Text>
          )}
          {dependents > 0 && (
            <Tooltip title={`撤销此项将一并撤销 ${dependents} 条关联变更`}>
              <Tag className="m-0">级联 {dependents} 项</Tag>
            </Tooltip>
          )}
          {provenance.length > 0 && (
            <Tooltip title={provenance[0].quote || provenanceSummary(provenance)}>
              <Tag className="m-0">{provenanceSummary(provenance)}</Tag>
            </Tooltip>
          )}
          {issues.length > 0 && (
            <Tooltip
              title={
                <ul className="m-0 pl-4">
                  {issues.map((issue, index) => (
                    <li key={`${issue.code}:${index}`}>{issue.message}</li>
                  ))}
                </ul>
              }
            >
              <StatusMark state="partial" label="待完善" />
            </Tooltip>
          )}
          {evidence.length > 0 && (
            <Popover
              trigger="click"
              placement="bottomLeft"
              title="材料证据"
              content={
                <div className="max-h-review-code w-review-evidence max-w-full overflow-auto">
                  <ReviewEvidence evidence={evidence} />
                </div>
              }
            >
              <Button
                size="small"
                type="text"
                aria-label={`查看 ${item.display_name} 的证据（${evidence.length} 条）`}
                icon={<FileText size={13} />}
              >
                {evidence.length}
              </Button>
            </Popover>
          )}
        </div>
        <div
          className="flex min-w-0 items-center gap-1 text-xs"
          title={`${fieldLabel(first?.path ?? "display_name")}：${before} → ${after}`}
        >
          <Text type="secondary" className="max-w-2/5 truncate line-through">
            {before}
          </Text>
          <Text type="secondary">→</Text>
          <strong className="truncate">{after}</strong>
          {changes.length > 1 && <Text type="secondary">+{changes.length - 1}</Text>}
        </div>
        {error && (
          <div role="alert" className="flex flex-col gap-1">
            <Text type="danger" className="text-xs">
              {error.message}
            </Text>
            {!!error.blockers?.length && onFocusBlocker && (
              <div className="flex flex-wrap gap-1">
                {error.blockers.map((blocker) => (
                  <Button
                    key={`${blocker.target_id}:${blocker.event_id ?? ""}`}
                    size="small"
                    type="link"
                    className="h-auto p-0 text-xs"
                    onClick={() => onFocusBlocker(blocker.target_id)}
                  >
                    定位「{blocker.display_name}」
                  </Button>
                ))}
              </div>
            )}
          </div>
        )}
      </div>
      {canUndo && (
        <div className="flex shrink-0 gap-1">
          <Tooltip
            title={
              busy && !undoing
                ? "正在刷新修改清单，请稍候"
                : dependents > 0
                  ? `撤销此项修改（将一并撤销 ${dependents} 条关联变更）`
                  : "撤销此项修改"
            }
          >
            <Button
              size="small"
              loading={undoing}
              disabled={busy}
              aria-label={`撤销 ${item.display_name}`}
              icon={<RotateCcw size={13} />}
              onClick={() => onUndo(item)}
            >
              撤销
            </Button>
          </Tooltip>
        </div>
      )}
    </article>
  );
}
