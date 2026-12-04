import { Alert, Button, Descriptions, Form, Modal, Select, Steps, Typography, Upload } from "antd";
import { FileUp } from "lucide-react";
import { useRef, useState } from "react";
import { ApiError, importApi } from "../api/client";
import type { ImportConfirmed, ImportPreview } from "../api/types";
import { newId } from "../lib/id";
import { TranslationReport } from "./TranslationReport";

export function ImportDialog({ open, workspaceId, maxFileMb = 20, onClose, onConfirmed }: { open: boolean; workspaceId: string; maxFileMb?: number; onClose: () => void; onConfirmed: (result: ImportConfirmed) => void }) {
  return <Modal closable={{ "aria-label": "关闭导入弹窗" }} open={open} onCancel={onClose} title="导入本体文件" footer={null} width="var(--review-dialog-width)" destroyOnHidden><ImportFlow key={`${workspaceId}:${open}`} workspaceId={workspaceId} maxFileMb={maxFileMb} onClose={onClose} onConfirmed={onConfirmed} /></Modal>;
}

function ImportFlow({ workspaceId, maxFileMb, onClose, onConfirmed }: { workspaceId: string; maxFileMb: number; onClose: () => void; onConfirmed: (result: ImportConfirmed) => void }) {
  const [adapter, setAdapter] = useState("ossie-0.2");
  const [file, setFile] = useState<File | null>(null);
  const [preview, setPreview] = useState<ImportPreview | null>(null);
  const [confirmed, setConfirmed] = useState<ImportConfirmed | null>(null);
  const [step, setStep] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [expired, setExpired] = useState(false);
  const submitting = useRef(false);
  const sequence = useRef(0);
  const confirmKey = useRef(newId());
  const reset = () => {
    sequence.current += 1;
    setPreview(null); setConfirmed(null); setStep(0); setError(""); setExpired(false);
    confirmKey.current = newId();
  };
  const load = async () => {
    if (!file || submitting.current) return;
    submitting.current = true; setBusy(true); setError("");
    const current = ++sequence.current;
    try {
      const result = await importApi.preview(workspaceId, adapter, file);
      if (current !== sequence.current) return;
      setPreview(result); setConfirmed(null); setStep(1); setExpired(false); confirmKey.current = newId();
    } catch (e) { if (current === sequence.current) setError(e instanceof Error ? e.message : "预览失败"); }
    finally { submitting.current = false; setBusy(false); }
  };
  const confirm = async () => {
    if (!preview || submitting.current || expired || preview.document_error || confirmed) return;
    submitting.current = true; setBusy(true); setError("");
    try {
      const result = await importApi.confirm(workspaceId, adapter, preview.import_id, { content_sha256: preview.content_sha256, expected_current_version_id: preview.base_version_id, idempotency_key: confirmKey.current });
      if (result.issues.length > 0) {
        setConfirmed(result);
      } else {
        onConfirmed(result);
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : "确认失败");
      if (e instanceof ApiError && ["IMPORT_BASE_CHANGED", "IMPORT_IDENTITIES_CHANGED", "IMPORT_ARTIFACT_CHANGED", "IMPORT_CONTENT_CHANGED"].includes(e.code)) setExpired(true);
      if (e instanceof ApiError && e.code === "IMPORT_ALREADY_CONFIRMED") setExpired(true);
    } finally { submitting.current = false; setBusy(false); }
  };
  const conversionErrorCount = preview ? preview.report.issues.filter((i) => i.outcome === "error").length : 0;
  return (
    <div className="flex min-w-0 flex-col gap-4">
      <Steps size="small" current={step} items={[{ title: "选择文件" }, { title: "预览报告" }, { title: "写入草稿" }]} />
      {error && <Alert type="error" showIcon message={error} />}
      {step === 0 && <Form layout="vertical">
        <Form.Item label="文件格式">
          <Select aria-label="文件格式" value={adapter} disabled={busy} onChange={(value) => { reset(); setAdapter(value); setFile(null); }} options={[{ value: "ossie-0.2", label: "Apache Ossie 0.2（JSON / ZIP）" }, { value: "ontofoundry-core-1", label: "OntoFoundry core-1（单文件 / 完整包）" }]} />
        </Form.Item>
        <Form.Item label="本体文件" extra={`支持 UTF-8 JSON 或 ZIP，最大 ${maxFileMb} MB。`}>
          <Upload accept=".json,.zip" maxCount={1} disabled={busy} fileList={file ? [{ uid: "import-file", name: file.name, status: "done" }] : []} beforeUpload={(next) => {
            reset();
            if (next.size > maxFileMb * 1024 * 1024) { setFile(null); setError("文件超过上传限制"); }
            else setFile(next);
            return false;
          }} onRemove={() => { reset(); setFile(null); }}>
            <Button icon={<FileUp size={15} />}>选择本体文件</Button>
          </Upload>
        </Form.Item>
        <Typography.Paragraph type="secondary">先查看转换结果，确认后直接写入新会话草稿，完善并检查后再发布。</Typography.Paragraph>
      </Form>}
      {preview && step > 0 && <>
        <Descriptions size="small" column={2} items={[
          { key: "file", label: "文件", children: preview.filename, span: 2 },
          { key: "create", label: "新增", children: preview.proposal_summary.create },
          { key: "update", label: "更新", children: preview.proposal_summary.update },
          { key: "same", label: "不变", children: preview.proposal_summary.unchanged },
          { key: "blocked", label: "阻断", children: preview.proposal_summary.blocked.length },
        ]} />
        {preview.document_error && <Alert type="error" showIcon message="文件未通过校验，请修正后重新选择文件。" />}
        {!!preview.proposal_summary.blocked.length && <Alert type="warning" showIcon message="部分内容与当前模型冲突，其他合法内容仍可写入草稿。" description={preview.proposal_summary.blocked.map((b) => b.reason).filter((value, i, all) => all.indexOf(value) === i).join("；")} />}
        {step === 1 && <div className="max-h-review-code overflow-auto"><TranslationReport report={preview.report} idMap={preview.id_map} /></div>}
        {step === 2 && !confirmed && <Alert type="info" showIcon message="确认后将创建独立会话并写入草稿" description={`已发布内容保持原样。${conversionErrorCount ? `另有 ${conversionErrorCount} 条未能转换的条目保留在转换报告中，可在编辑器或对话中补充。` : "可在建模页查看未发布修改、逐条撤销或继续编辑后发布。"}`} />}
        {step === 2 && confirmed && (
          <div className="flex min-w-0 flex-col gap-3">
            <Alert
              type="warning"
              showIcon
              message={`已写入新会话草稿（共 ${confirmed.written_count} 项），另有 ${confirmed.issues.length} 项待完善`}
              description="以下完整性问题不影响写入草稿，但在发布前需在编辑器或对话中补全绑定。"
            />
            <ul className="m-0 max-h-review-code list-disc overflow-auto pl-5 text-sm text-ink-2">
              {confirmed.issues.map((issue, index) => (
                <li key={`${issue.code}:${issue.element_id ?? index}:${index}`}>{issue.message}</li>
              ))}
            </ul>
          </div>
        )}
      </>}
      <div className="flex justify-end gap-2 border-t border-rule pt-4">
        {confirmed ? (
          <>
            <Button onClick={onClose}>关闭</Button>
            <Button type="primary" onClick={() => onConfirmed(confirmed)}>进入会话</Button>
          </>
        ) : (
          <>
            <Button disabled={busy} onClick={onClose}>取消</Button>
            {step > 0 && <Button disabled={busy} onClick={() => { if (step === 2 && !expired) setStep(1); else reset(); }}>上一步</Button>}
            {step === 0 ? <Button type="primary" disabled={!file} loading={busy} onClick={() => void load()}>预览转换</Button> : expired ? <Button type="primary" loading={busy} onClick={() => void load()}>重新预览</Button> : step === 1 ? <Button type="primary" disabled={preview?.document_error} onClick={() => setStep(2)}>下一步</Button> : <Button type="primary" loading={busy} onClick={() => void confirm()}>写入草稿</Button>}
          </>
        )}
      </div>
    </div>
  );
}
