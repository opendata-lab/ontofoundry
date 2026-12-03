import { Table, Tooltip, Typography } from "antd";
import type { FieldChange } from "../../api/types";
import { parseActionField, type ActionFieldLine } from "../../lib/actionFormat";
import { fieldLabel } from "./elementMeta";
import { valueText } from "./reviewMeta";

const { Text } = Typography;

const isEmpty = (value: unknown) =>
  value === null || value === undefined || value === "" || (Array.isArray(value) && value.length === 0);

/** Renders parsed action parameter/effect lines with resolved names and UUID tooltips. */
export function ActionFieldLines({ lines }: { lines: ActionFieldLine[] }) {
  return (
    <span className="flex flex-col gap-0.5">
      {lines.map((line) => (
        <span key={line.key}>
          {line.prefix}
          {line.refId ? (
            <Tooltip title={line.refId}>
              <span>{line.targetLabel}</span>
            </Tooltip>
          ) : (
            line.targetLabel
          )}
          {line.suffix}
        </span>
      ))}
    </span>
  );
}

const cell = (
  path: string,
  value: unknown,
  removed: boolean,
  names?: Map<string, string>,
  actionNames?: Map<string, string>,
) => {
  if (isEmpty(value)) return <Text type="secondary">（空）</Text>;
  const actionLines = parseActionField(path, value, actionNames ?? names);
  return (
    <span className={`text-xs whitespace-pre-wrap break-all ${removed ? "text-danger line-through" : "text-success"}`}>
      {/* Shown by name; the change itself is the id, kept in the tooltip for same-named items. */}
      {actionLines !== null
        ? <ActionFieldLines lines={actionLines} />
        : typeof value === "string" && names?.has(value)
          ? <Tooltip title={value}><span>{names.get(value)}</span></Tooltip>
          : valueText(value)}
    </span>
  );
};

/** Field-by-field before/after, reused by unpublished changes, history, and publish preview. */
export function FieldDiff({
  changes,
  beforeLabel = "当前值",
  afterLabel = "修改后",
  limit,
  names,
  beforeNames,
  actionNames,
  beforeActionNames,
}: {
  changes: FieldChange[];
  beforeLabel?: string;
  afterLabel?: string;
  limit?: number;
  /** Element names by id, so reference fields read as names (after side). */
  names?: Map<string, string>;
  /** Element names for the before column; defaults to `names`. */
  beforeNames?: Map<string, string>;
  /** Qualified names (`owner.property`, `link（src → tgt）`) for action parameters/effects (after side). */
  actionNames?: Map<string, string>;
  /** Qualified names for action parameters/effects (before side); defaults to `actionNames ?? beforeNames ?? names`. */
  beforeActionNames?: Map<string, string>;
}) {
  const rows = limit ? changes.slice(0, limit) : changes;
  if (!rows.length) return null;
  const resolvedBefore = beforeNames ?? names;
  const resolvedAfterAction = actionNames ?? names;
  const resolvedBeforeAction = beforeActionNames ?? actionNames ?? resolvedBefore;
  return (
    <div className="flex flex-col gap-1">
      <Table
        size="small"
        rowKey="path"
        pagination={false}
        dataSource={rows}
        columns={[
          { title: "字段", key: "path", width: 140, render: (_, c) => fieldLabel(c.path) },
          { title: beforeLabel, key: "before", render: (_, c) => cell(c.path, c.before, true, resolvedBefore, resolvedBeforeAction) },
          {
            title: afterLabel,
            key: "after",
            render: (_, c) => cell(c.path, c.after, false, names, resolvedAfterAction),
          },
        ]}
      />
      {limit && changes.length > limit && (
        <Text type="secondary" className="text-xs">
          另有 {changes.length - limit} 处修改
        </Text>
      )}
    </div>
  );
}
