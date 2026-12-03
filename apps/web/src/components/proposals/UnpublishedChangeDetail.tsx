import { Alert, Button, Descriptions, Modal, Tag, Typography } from "antd";
import { RotateCcw } from "lucide-react";
import type {
  Draft,
  DraftIssue,
  DraftIssueCategory,
  EvidenceView,
  ImportProvenance,
  TargetKind,
  UnpublishedChange,
} from "../../api/types";
import { useConnectionNames } from "../../hooks/useConnectionNames";
import type { UndoItemError } from "../../hooks/useUnpublishedChanges";
import { ActionDefinitionTag } from "../elements/ActionPanel";
import { SectionTitle, StatusMark } from "../layout";
import { ElementChangeHistory } from "./ElementChangeHistory";
import { ISSUE_CATEGORY_LABEL, UNPUBLISHED_ACTION } from "./elementMeta";
import { ReviewEvidence } from "./EvidencePopover";
import { FieldDiff } from "./FieldDiff";
import {
  formatChangeActor,
  qualifiedUnpublishedNames,
  reviewKindName,
  unpublishedElementNames,
  unpublishedFieldChanges,
} from "./reviewMeta";

const { Text } = Typography;

function issueCategoryLabel(category?: string): string {
  if (!category) return "待完善";
  return ISSUE_CATEGORY_LABEL[category as DraftIssueCategory] ?? category;
}

function formatLineRange(start?: number | null, end?: number | null): string {
  if (start == null) return "";
  if (end != null && end !== start) return `第 ${start}–${end} 行`;
  return `第 ${start} 行`;
}

export function UnpublishedChangeDetail({
  item,
  items,
  draft,
  technical,
  evidence,
  provenance = [],
  issues,
  error,
  busy,
  undoing,
  canEdit = true,
  workspaceId,
  sessionId,
  sessionRevision,
  onUndo,
  onInspect,
  onClose,
}: {
  item: UnpublishedChange;
  items: UnpublishedChange[];
  draft: Draft;
  technical: string;
  evidence: EvidenceView[];
  provenance?: ImportProvenance[];
  issues: DraftIssue[];
  error?: UndoItemError;
  busy: boolean;
  undoing: boolean;
  canEdit?: boolean;
  workspaceId: string;
  sessionId: string;
  sessionRevision?: number;
  onUndo: (item: UnpublishedChange) => void;
  onInspect?: (kind: TargetKind, id: string) => void;
  onClose: () => void;
}) {
  const changes = unpublishedFieldChanges(item);
  const connectionNames = useConnectionNames(workspaceId);
  const names = new Map([...connectionNames, ...unpublishedElementNames(draft, items)]);
  const beforeActionNames = new Map([
    ...connectionNames,
    ...qualifiedUnpublishedNames(draft, items, "before"),
  ]);
  const afterActionNames = new Map([
    ...connectionNames,
    ...qualifiedUnpublishedNames(draft, items, "after"),
  ]);
  const actor = formatChangeActor(item);
  const canUndo = canEdit && Boolean(item.undo_event_id);
  const dependents = item.dependent_event_ids.length;

  return (
    <Modal
      open
      onCancel={onClose}
      width="var(--review-detail-width)"
      title={
        <div className="flex flex-wrap items-center gap-2 pr-8">
          <span>
            {UNPUBLISHED_ACTION[item.action]}
            {reviewKindName(item.target_kind)} · {item.display_name}
          </span>
          {item.target_kind === "action" && <ActionDefinitionTag />}
          {technical && <code className="text-xs font-normal text-muted">{technical}</code>}
        </div>
      }
      footer={
        <div className="flex items-center gap-3">
          <Text type="secondary" className="mr-auto text-left text-xs">
            {canUndo
              ? busy && !undoing
                ? "正在刷新修改清单，确认最新内容后再撤销。"
                : dependents > 0
                  ? `撤销将恢复该元素，并级联撤销 ${dependents} 条关联变更。`
                  : "撤销将恢复该元素到修改前状态。"
              : canEdit
                ? "该修改不可逐条撤销（如合并或升级前的历史变更）。"
                : "只读模式下不可撤销修改。"}
          </Text>
          {item.action !== "removed" && onInspect && (
            <Button disabled={busy} onClick={() => onInspect(item.target_kind, item.target_id)}>
              {item.target_kind === "value_type" ? "打开值类型目录" : "查看元素"}
            </Button>
          )}
          {canUndo && (
            <Button
              danger
              loading={undoing}
              disabled={busy}
              icon={<RotateCcw size={14} />}
              aria-label={`撤销 ${item.display_name}`}
              onClick={() => onUndo(item)}
            >
              撤销修改
            </Button>
          )}
          <Button onClick={onClose}>关闭</Button>
        </div>
      }
    >
      <div className="flex max-h-review-detail flex-col gap-4 overflow-auto">
        {error && (
          <Alert
            type="error"
            showIcon
            message={error.message}
            description={
              error.blockers?.length ? (
                <ul className="m-0 pl-4 text-xs">
                  {error.blockers.map((blocker) => (
                    <li key={`${blocker.target_id}:${blocker.event_id ?? ""}`}>
                      {blocker.display_name}：{blocker.reason}
                    </li>
                  ))}
                </ul>
              ) : undefined
            }
          />
        )}
        {issues.length > 0 && (
          <section className="flex flex-col gap-2 border-b border-rule pb-4">
            <SectionTitle title="发布前问题" note={`${issues.length} 项`} />
            <ul className="m-0 flex list-none flex-col gap-1 p-0">
              {issues.map((issue, index) => (
                <li key={`${issue.code}:${index}`} className="flex flex-wrap items-center gap-2 text-xs">
                  <Tag className="m-0">{issueCategoryLabel(issue.category)}</Tag>
                  <StatusMark state="partial" label={issue.message} />
                </li>
              ))}
            </ul>
          </section>
        )}
        <section className="flex flex-col gap-2 border-b border-rule pb-4">
          <SectionTitle title="修改摘要" />
          <Descriptions
            size="small"
            column={2}
            items={[
              { key: "action", label: "变更方式", children: UNPUBLISHED_ACTION[item.action] },
              { key: "actor", label: "修改人", children: actor || "—" },
              ...(item.owner_label
                ? [{ key: "owner", label: "所属对象", children: item.owner_label }]
                : []),
              ...(item.at
                ? [
                    {
                      key: "at",
                      label: "最近修改",
                      children: new Date(item.at).toLocaleString("zh-CN", { hour12: false }),
                    },
                  ]
                : []),
              ...(dependents > 0
                ? [{ key: "deps", label: "撤销级联", children: `一并撤销 ${dependents} 条关联变更` }]
                : []),
            ]}
          />
        </section>
        <section className="flex flex-col gap-2 border-b border-rule pb-4">
          <SectionTitle title="字段差异" note={`${changes.length} 处改动`} />
          {changes.length > 0 ? (
            <FieldDiff
              changes={changes}
              beforeLabel="修改前"
              afterLabel="当前草稿"
              names={names}
              beforeActionNames={beforeActionNames}
              actionNames={afterActionNames}
            />
          ) : (
            <Text type="secondary" className="text-xs">
              无字段差异
            </Text>
          )}
        </section>
        {provenance.length > 0 && (
          <section className="flex flex-col gap-2 border-b border-rule pb-4" aria-label="导入出处">
            <SectionTitle title="导入出处" note={`${provenance.length} 处来源`} />
            <div className="flex flex-col gap-2">
              {provenance.map((entry, index) => {
                const lines = formatLineRange(entry.line_start, entry.line_end);
                const location = [lines, entry.source_path || entry.json_pointer].filter(Boolean).join(" · ");
                return (
                  <div key={`${entry.source_path ?? ""}:${entry.line_start ?? index}:${index}`} className="flex flex-col gap-1 border-b border-rule-soft py-2 last:border-b-0 last:pb-0">
                    <SectionTitle title={entry.source_name || "导入文件"} note={location || undefined} />
                    {entry.quote ? (
                      <blockquote className="m-0 border-l-2 border-rule-strong pl-3 text-sm whitespace-pre-wrap">
                        {entry.quote}
                      </blockquote>
                    ) : entry.message ? (
                      <Text type="secondary" className="text-xs">
                        {entry.message}
                      </Text>
                    ) : null}
                  </div>
                );
              })}
            </div>
          </section>
        )}
        <section className="flex flex-col gap-2 border-b border-rule pb-4">
          <SectionTitle title="材料证据" note={`${evidence.length} 条引用`} />
          <ReviewEvidence evidence={evidence} />
        </section>
        <section className="flex flex-col gap-2">
          <SectionTitle title="修改记录" />
          <ElementChangeHistory
            workspaceId={workspaceId}
            sessionId={sessionId}
            targetId={item.target_id}
            refreshKey={sessionRevision}
            names={names}
          />
        </section>
      </div>
    </Modal>
  );
}
