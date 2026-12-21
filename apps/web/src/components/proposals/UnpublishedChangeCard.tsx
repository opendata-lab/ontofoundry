import { Button, Popover, Tooltip, Typography } from "antd";
import { RotateCcw } from "lucide-react";
import type { DraftIssue, EvidenceView, FieldChange, ImportProvenance, UnpublishedChange } from "../../api/types";
import type { UndoItemError } from "../../hooks/useUnpublishedChanges";
import { ActionDefinitionTag } from "../elements/ActionPanel";
import { StatusMark } from "../layout";
import { fieldLabel, UNPUBLISHED_ACTION } from "./elementMeta";
import { ReviewEvidence } from "./EvidencePopover";
import { formatChangeActor, reviewKindName, unpublishedFieldChanges, valueText } from "./reviewMeta";

const { Text } = Typography;

const ACTION_TAG_CLASS: Record<UnpublishedChange["action"], string> = {
  added: "of-change-tag of-change-tag-added",
  updated: "of-change-tag of-change-tag-updated",
  removed: "of-change-tag of-change-tag-removed",
};

const PREVIEW_FIELD_PRIORITY = [
  "description",
  "value_kind",
  "expression",
  "table_name",
  "binding_mode",
  "multiplicity",
  "tags",
  "display_name",
  "name",
];

function isBlank(value: unknown): boolean {
  return value == null || value === "" || (Array.isArray(value) && value.length === 0);
}

function previewText(value: unknown): string {
  if (Array.isArray(value) && value.length > 0 && value.every((entry) => typeof entry === "string")) {
    return value.join("、");
  }
  return valueText(value);
}

function isTrivialSnapshotValue(path: string, value: unknown): boolean {
  if (isBlank(value) || value === false) return true;
  return path === "owner_type_id" || path === "source_type_id" || path === "target_type_id";
}

function fieldPriority(path: string): number {
  const index = PREVIEW_FIELD_PRIORITY.indexOf(path);
  return index === -1 ? PREVIEW_FIELD_PRIORITY.length : index;
}

function selectPreviewChanges(item: UnpublishedChange, changes: FieldChange[]): {
  shown: FieldChange[];
  extraCount: number;
} {
  if (item.action === "updated") {
    const ordered = [...changes].sort((a, b) => fieldPriority(a.path) - fieldPriority(b.path));
    return { shown: ordered.slice(0, 2), extraCount: Math.max(0, ordered.length - 2) };
  }
  const valueOf = (change: FieldChange) => (item.action === "added" ? change.after : change.before);
  const meaningful = changes
    .filter((change) => !isTrivialSnapshotValue(change.path, valueOf(change)))
    .sort((a, b) => fieldPriority(a.path) - fieldPriority(b.path));
  const nonIdentity = meaningful.filter((change) => change.path !== "display_name" && change.path !== "name");
  const pool = nonIdentity.length > 0 ? nonIdentity : meaningful;
  return { shown: pool.slice(0, 2), extraCount: Math.max(0, pool.length - 2) };
}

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
  const { shown, extraCount } = selectPreviewChanges(item, changes);
  const actor = formatChangeActor(item);
  const dependents = item.dependent_event_ids.length;
  const canUndo = canEdit && Boolean(item.undo_event_id);
  const hasMetaChips =
    item.target_kind !== "object_type" ||
    dependents > 0 ||
    provenance.length > 0 ||
    issues.length > 0;

  return (
    <article
      tabIndex={0}
      data-row={item.target_id}
      aria-label={`${reviewKindName(item.target_kind)} ${item.display_name}，${UNPUBLISHED_ACTION[item.action]}${actor ? `，${actor}` : ""}。按 Enter 查看详情`}
      className="of-change-card cursor-pointer outline-none"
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
      <header className="flex flex-wrap items-center justify-between gap-x-2 gap-y-1.5 border-b border-rule-soft bg-rail px-3 py-2">
        <div className="flex min-w-0 flex-wrap items-center gap-1.5">
          <span className={ACTION_TAG_CLASS[item.action]}>{UNPUBLISHED_ACTION[item.action]}</span>
          <span className="truncate text-sm font-semibold text-ink" title={item.display_name}>
            {item.display_name}
          </span>
          {technical && technical !== item.display_name && (
            <code className="truncate text-xs text-muted" title={technical}>
              {technical}
            </code>
          )}
        </div>
        <div className="ml-auto flex shrink-0 flex-wrap items-center gap-2">
          {(actor || evidence.length > 0) && (
            <span className="inline-flex items-center gap-1 text-xs text-muted">
              {actor && <span>{actor}</span>}
              {actor && evidence.length > 0 && <span aria-hidden="true">·</span>}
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
                    className="h-auto px-1 py-0 text-xs text-muted"
                    aria-label={`查看 ${item.display_name} 的证据（${evidence.length} 条）`}
                  >
                    {evidence.length} 条证据
                  </Button>
                </Popover>
              )}
            </span>
          )}
          {canUndo && (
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
                icon={<RotateCcw size={12} />}
                onClick={() => onUndo(item)}
              >
                撤销
              </Button>
            </Tooltip>
          )}
        </div>
      </header>
      <div className="flex flex-col gap-1.5 px-3 py-2 text-xs">
        {hasMetaChips && (
          <div className="flex flex-wrap items-center gap-1.5">
            {item.target_kind !== "object_type" && (
              <span className="of-change-tag">{reviewKindName(item.target_kind)}</span>
            )}
            {item.target_kind === "action" && <ActionDefinitionTag />}
            {dependents > 0 && (
              <Tooltip title={`撤销此项将一并撤销 ${dependents} 条关联变更`}>
                <span className="of-change-tag">级联 {dependents} 项</span>
              </Tooltip>
            )}
            {provenance.length > 0 && (
              <Tooltip title={provenance[0].quote || provenanceSummary(provenance)}>
                <span className="of-change-tag">{provenanceSummary(provenance)}</span>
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
          </div>
        )}
        {shown.length > 0 ? (
          <div className="flex flex-col gap-1 leading-base">
            {shown.map((change) => {
              const label = fieldLabel(change.path);
              const beforeBlank = isBlank(change.before);
              const afterBlank = isBlank(change.after);
              if (item.action === "added" || (item.action === "updated" && beforeBlank && !afterBlank)) {
                return (
                  <div key={change.path} className="wrap-anywhere">
                    <span className="text-muted">{label}：</span>
                    <span className="of-diff-add">+ {previewText(change.after)}</span>
                  </div>
                );
              }
              if (item.action === "removed") {
                return (
                  <div key={change.path} className="wrap-anywhere">
                    <span className="text-muted">{label}：</span>
                    <span className="of-diff-del">- {previewText(change.before)}</span>
                  </div>
                );
              }
              return (
                <div key={change.path} className="wrap-anywhere">
                  <span className="text-muted">{label}：</span>
                  <span className="of-diff-del">{previewText(change.before)}</span>
                  <span className="mx-1.5 text-subtle" aria-hidden="true">→</span>
                  {afterBlank ? (
                    <Text type="secondary" className="text-xs">（空）</Text>
                  ) : (
                    <span className="of-diff-add">{previewText(change.after)}</span>
                  )}
                </div>
              );
            })}
            {extraCount > 0 && (
              <Text type="secondary" className="text-xs">
                +{extraCount} 项字段变化
              </Text>
            )}
          </div>
        ) : (
          <div className="leading-base">
            <span className="of-diff-add">
              + {item.action === "added" ? `新建${reviewKindName(item.target_kind)} ${item.display_name}` : "补充材料证据"}
            </span>
          </div>
        )}
        {error && (
          <div role="alert" className="flex flex-col gap-1 pt-0.5">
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
    </article>
  );
}
