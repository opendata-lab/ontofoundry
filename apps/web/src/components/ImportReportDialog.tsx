import { Alert, Modal, Spin, Typography } from "antd";
import { useEffect, useState } from "react";
import { importApi } from "../api/client";
import type { ImportConfirmed, ImportPreview, ImportSource, ModelingSession } from "../api/types";
import { TranslationReport } from "./TranslationReport";

// `onChanged` is accepted as a no-op compatibility prop until legacy ProposalPanel is removed.
type ImportReportDialogProps = {
  open: boolean;
  source: ImportSource;
  session: ModelingSession;
  onClose: () => void;
  onChanged?: (result: ImportConfirmed & { batch_id: string | null }) => void;
};

export function ImportReportDialog(props: ImportReportDialogProps) {
  const { open, source, session } = props;
  return <ImportReportContent key={`${session.workspace_id}:${session.id}:${source.adapter}:${source.report_id}:${open}`} {...props} />;
}

function ImportReportContent({ open, source, session, onClose }: ImportReportDialogProps) {
  const [report, setReport] = useState<ImportPreview | null>(null);
  const [error, setError] = useState("");
  const { adapter, report_id: reportId } = source;
  const { workspace_id: workspaceId } = session;
  useEffect(() => {
    if (!open) return;
    let active = true;
    importApi
      .get(workspaceId, { adapter, report_id: reportId })
      .then((value) => { if (active) { setReport(value); setError(""); } })
      .catch((e: Error) => { if (active) setError(e.message); });
    return () => { active = false; };
  }, [open, adapter, reportId, workspaceId]);
  return <Modal closable={{ "aria-label": "关闭导入弹窗" }} open={open} onCancel={onClose} title="导入报告" footer={null} width="var(--review-detail-width)" destroyOnHidden>
    {error && <Alert type="error" showIcon message={error} />}
    {report ? <div className="max-h-review-detail overflow-auto flex flex-col gap-3">
      {!!report.proposal_summary.blocked.length && <Alert type="warning" showIcon message={`导入时有 ${report.proposal_summary.blocked.length} 项与当前模型冲突未写入`} description={[...new Set(report.proposal_summary.blocked.map((b) => b.reason))].join("；")} />}
      <Typography.Paragraph type="secondary" className="mb-0">{report.filename} · {report.adapter} · 历史转换报告保留导入时的结果，未转换条目可在编辑器或对话中补充</Typography.Paragraph>
      <TranslationReport report={report.report} idMap={report.id_map} />
    </div> : !error && <Spin tip="正在加载报告"><div className="h-32" /></Spin>}
  </Modal>;
}
