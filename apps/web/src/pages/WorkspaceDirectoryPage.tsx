import { Alert, App, Avatar, Button, Empty, Form, Input, Modal, Segmented, Table, Tag, Typography } from "antd";
import type { TableColumnsType } from "antd";
import { ArrowRight, Eye, LockKeyhole, Plus } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { api } from "../api/client";
import type { User, Workspace } from "../api/types";
import { ErrorSurface, LoadingSurface } from "../components/AsyncState";
import { PlatformFrame } from "../components/PlatformFrame";
import {
  PageBody,
  PageHeader,
  Panel,
  PageToolbar,
  StatusMark,
} from "../components/layout";
import { ROLE_LABELS } from "../hooks/useWorkspacePermissions";

const { Text } = Typography;

type NewWorkspace = { name: string; slug: string; description: string };
type WorkspaceStatusFilter = "active" | "disabled";

function formatDisabledAt(iso: string | null) {
  if (!iso) return "—";
  return new Date(iso).toLocaleString("zh-CN", { hour12: false });
}

export function WorkspaceDirectoryPage() {
  const navigate = useNavigate();
  const { message } = App.useApp();
  const [workspaces, setWorkspaces] = useState<Workspace[]>([]);
  const [user, setUser] = useState<User | null>(null);
  const [statusFilter, setStatusFilter] = useState<WorkspaceStatusFilter>("active");
  const [loadingList, setLoadingList] = useState(false);
  const [error, setError] = useState("");
  const [open, setOpen] = useState(false);
  const [creating, setCreating] = useState(false);
  const [formError, setFormError] = useState("");
  const [form] = Form.useForm<NewWorkspace>();
  const [disableTarget, setDisableTarget] = useState<Workspace | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<Workspace | null>(null);
  const [confirmName, setConfirmName] = useState("");
  const [actionBusy, setActionBusy] = useState(false);
  const [actionError, setActionError] = useState("");
  const [restoringId, setRestoringId] = useState<string | null>(null);
  const listRequestSeq = useRef(0);

  const loadWorkspaces = useCallback(async (status: WorkspaceStatusFilter) => {
    const seq = ++listRequestSeq.current;
    setLoadingList(true);
    try {
      const data = await api.workspaces(status);
      if (seq !== listRequestSeq.current) return;
      setWorkspaces(data.items);
    } catch (reason) {
      if (seq !== listRequestSeq.current) return;
      setError(reason instanceof Error ? reason.message : "读取工作空间列表失败");
    } finally {
      if (seq === listRequestSeq.current) setLoadingList(false);
    }
  }, []);

  const load = useCallback(() => {
    setError("");
    const seq = ++listRequestSeq.current;
    Promise.all([api.workspaces(statusFilter === "disabled" ? "disabled" : undefined), api.me()])
      .then(([workspaceData, userData]) => {
        if (seq !== listRequestSeq.current) return;
        setWorkspaces(workspaceData.items);
        setUser(userData);
      })
      .catch((reason: Error) => setError(reason.message));
  }, [statusFilter]);

  useEffect(() => {
    const seq = ++listRequestSeq.current;
    Promise.all([api.workspaces(), api.me()])
      .then(([workspaceData, userData]) => {
        if (seq !== listRequestSeq.current) return;
        setWorkspaces(workspaceData.items);
        setUser(userData);
      })
      .catch((reason: Error) => setError(reason.message));
  }, []);

  const handleStatusChange = (next: WorkspaceStatusFilter) => {
    setStatusFilter(next);
    void loadWorkspaces(next);
  };

  const createWorkspace = async (values: NewWorkspace) => {
    setCreating(true);
    setFormError("");
    try {
      const workspace = await api.createWorkspace({ ...values, description: values.description ?? "" });
      setOpen(false);
      navigate("/workspaces/" + workspace.id + "/view");
    } catch (reason) {
      setFormError(reason instanceof Error ? reason.message : "工作空间创建失败");
    } finally {
      setCreating(false);
    }
  };

  const openDisableModal = (workspace: Workspace) => {
    setActionError("");
    setDisableTarget(workspace);
  };

  const confirmDisable = async () => {
    if (!disableTarget) return;
    setActionBusy(true);
    setActionError("");
    try {
      await api.disableWorkspace(disableTarget.id);
      message.success(`已停用「${disableTarget.name}」`);
      setDisableTarget(null);
      await loadWorkspaces(statusFilter);
    } catch (reason) {
      setActionError(reason instanceof Error ? reason.message : "停用工作空间失败");
    } finally {
      setActionBusy(false);
    }
  };

  const handleRestore = async (workspace: Workspace) => {
    setRestoringId(workspace.id);
    try {
      await api.restoreWorkspace(workspace.id);
      message.success(`已恢复「${workspace.name}」`);
      await loadWorkspaces(statusFilter);
    } catch (reason) {
      message.error(reason instanceof Error ? reason.message : "恢复工作空间失败");
    } finally {
      setRestoringId(null);
    }
  };

  const openDeleteModal = (workspace: Workspace) => {
    setActionError("");
    setConfirmName("");
    setDeleteTarget(workspace);
  };

  const confirmDelete = async () => {
    if (!deleteTarget) return;
    setActionBusy(true);
    setActionError("");
    try {
      await api.deleteWorkspace(deleteTarget.id);
      message.success(`已彻底删除「${deleteTarget.name}」`);
      setDeleteTarget(null);
      setConfirmName("");
      await loadWorkspaces(statusFilter);
    } catch (reason) {
      setActionError(reason instanceof Error ? reason.message : "彻底删除工作空间失败");
    } finally {
      setActionBusy(false);
    }
  };

  if (error) return <ErrorSurface message={error} retry={load} />;
  if (!user) return <LoadingSurface label="正在读取工作空间目录…" />;

  const isPlatformAdmin = user.is_platform_admin;
  const showingDisabled = isPlatformAdmin && statusFilter === "disabled";

  const renderWorkspaceIdentity = (workspace: Workspace) => (
    <>
      <Avatar aria-hidden="true" shape="square" className="bg-accent-soft text-sm font-semibold text-accent">
        {workspace.name.slice(0, 1)}
      </Avatar>
      <span className="flex min-w-0 flex-col gap-1">
        <span className="inline-flex items-center gap-2">
          <strong className="text-ink">{workspace.name}</strong>
          {workspace.is_public && (
            <Tag className="m-0 border-0 bg-accent-soft text-accent">公开</Tag>
          )}
        </span>
        <Text type="secondary" className="text-xs">
          {workspace.description || "尚未填写空间说明"}
        </Text>
      </span>
    </>
  );

  const columns: TableColumnsType<Workspace> = [
    {
      title: "工作空间",
      key: "name",
      render: (_, workspace) =>
        showingDisabled ? (
          <div className="flex min-w-0 items-center gap-3">{renderWorkspaceIdentity(workspace)}</div>
        ) : (
          <Link to={"/workspaces/" + workspace.id + "/view"} className="flex min-w-0 items-center gap-3">
            {renderWorkspaceIdentity(workspace)}
          </Link>
        ),
    },
    { title: "业务对象", dataIndex: "object_type_count", className: "tabular-nums" },
    { title: "本体关系", dataIndex: "link_type_count", className: "tabular-nums" },
    {
      title: "发布版本",
      key: "version",
      render: (_, workspace) => (
        <StatusMark
          state={workspace.current_version ? "mapped" : "unmapped"}
          label={workspace.current_version ? `v${workspace.current_version} · 已发布` : "尚未发布"}
        />
      ),
    },
    ...(showingDisabled
      ? [
          {
            title: "停用时间",
            key: "disabled_at",
            className: "tabular-nums text-xs text-muted",
            render: (_: unknown, workspace: Workspace) => formatDisabledAt(workspace.disabled_at),
          },
          {
            title: "操作",
            key: "actions",
            align: "right" as const,
            render: (_: unknown, workspace: Workspace) => (
              <div className="inline-flex items-center justify-end gap-2">
                <Button
                  type="link"
                  size="small"
                  loading={restoringId === workspace.id}
                  onClick={() => void handleRestore(workspace)}
                >
                  恢复
                </Button>
                <Button type="link" size="small" danger onClick={() => openDeleteModal(workspace)}>
                  彻底删除
                </Button>
              </div>
            ),
          },
        ]
      : [
          {
            title: "访问权限",
            key: "access",
            render: (_: unknown, workspace: Workspace) => (
              <span className="inline-flex items-center gap-2 text-xs text-muted">
                {!workspace.role ? (
                  <Eye size={14} aria-label="只读访问" />
                ) : !workspace.is_public ? (
                  <LockKeyhole size={14} aria-label="私有空间" />
                ) : null}
                {workspace.role === "admin"
                  ? "空间管理员"
                  : workspace.role
                    ? ROLE_LABELS[workspace.role]
                    : "只读访问"}
              </span>
            ),
          },
          {
            title: "",
            key: "open",
            align: isPlatformAdmin ? ("right" as const) : undefined,
            render: (_: unknown, workspace: Workspace) =>
              isPlatformAdmin ? (
                <div className="inline-flex items-center justify-end gap-2">
                  <Button type="link" size="small" danger onClick={() => openDisableModal(workspace)}>
                    停用
                  </Button>
                  <Link to={"/workspaces/" + workspace.id + "/view"} aria-label={`进入 ${workspace.name}`}>
                    <ArrowRight size={14} aria-hidden="true" />
                  </Link>
                </div>
              ) : (
                <Link to={"/workspaces/" + workspace.id + "/view"} aria-label={`进入 ${workspace.name}`}>
                  <ArrowRight size={14} aria-hidden="true" />
                </Link>
              ),
          },
        ]),
  ];

  return (
    <PlatformFrame user={user}>
      <PageHeader title="工作空间" />
      <PageBody>
        <PageToolbar
          extra={
            <Text type="secondary" className="text-xs">
              {workspaces.length} 个{showingDisabled ? "已停用工作空间" : "工作空间"}
            </Text>
          }
        >
          <Button type="primary" icon={<Plus size={14} aria-hidden="true" />} onClick={() => setOpen(true)}>
            创建工作空间
          </Button>
          {isPlatformAdmin && (
            <Segmented<WorkspaceStatusFilter>
              aria-label="工作空间状态筛选"
              value={statusFilter}
              onChange={handleStatusChange}
              options={[
                { value: "active", label: "正常" },
                { value: "disabled", label: "已停用" },
              ]}
            />
          )}
        </PageToolbar>
        <Panel>
          <Table
            size="medium"
            loading={loadingList}
            classNames={{ header: { row: "text-xs" } }}
            rowKey="id"
            dataSource={workspaces}
            pagination={workspaces.length > 20 ? { pageSize: 20 } : false}
            locale={{
              emptyText: showingDisabled ? (
                <Empty description="没有已停用的工作空间。" />
              ) : (
                <Empty description="还没有工作空间。创建后即可上传材料并开始建模。">
                  <Button type="primary" onClick={() => setOpen(true)}>
                    创建工作空间
                  </Button>
                </Empty>
              ),
            }}
            columns={columns}
          />
        </Panel>
      </PageBody>
      <Modal
        open={open}
        title="创建工作空间"
        onCancel={() => !creating && setOpen(false)}
        closable={{ "aria-label": "关闭" }}
        okText={creating ? "正在创建…" : "创建工作空间"}
        okButtonProps={{ loading: creating }}
        cancelText="取消"
        onOk={() => form.submit()}
        destroyOnHidden
      >
        <Text type="secondary">空间名称在平台内不能重复。</Text>
        <Form<NewWorkspace>
          form={form}
          layout="vertical"
          className="mt-3"
          onFinish={(values) => void createWorkspace(values)}
        >
          <Form.Item name="name" label="空间名称" rules={[{ required: true, message: "请填写空间名称" }, { max: 120 }]}>
            <Input aria-label="空间名称" autoFocus />
          </Form.Item>
          <Form.Item
            name="slug"
            label="空间标识"
            extra="用于 API 地址，只能使用小写字母、数字和连字符。"
            rules={[
              { required: true, message: "请填写空间标识" },
              { pattern: /^[a-z][a-z0-9-]*$/, message: "以小写字母开头，只能使用小写字母、数字和连字符" },
            ]}
          >
            <Input aria-label="空间标识" placeholder="manufacturing-domain" />
          </Form.Item>
          <Form.Item name="description" label="空间说明" rules={[{ max: 1200 }]}>
            <Input.TextArea aria-label="空间说明" rows={3} />
          </Form.Item>
          {formError && <Alert type="error" showIcon title={formError} />}
        </Form>
      </Modal>
      <Modal
        open={disableTarget !== null}
        title="停用工作空间"
        onCancel={() => !actionBusy && setDisableTarget(null)}
        closable={{ "aria-label": "关闭" }}
        okText={actionBusy ? "正在停用…" : "确认停用"}
        okButtonProps={{ danger: true, loading: actionBusy }}
        cancelText="取消"
        onOk={() => void confirmDisable()}
        destroyOnHidden
      >
        <div className="flex flex-col gap-3">
          <Text>
            确定要停用「{disableTarget?.name}」吗？停用后，所有成员和问数网关将无法访问该空间；空间内的数据会保留，随时可以恢复。
          </Text>
          {actionError && <Alert type="error" showIcon title={actionError} />}
        </div>
      </Modal>
      <Modal
        open={deleteTarget !== null}
        title="彻底删除工作空间"
        onCancel={() => !actionBusy && setDeleteTarget(null)}
        closable={{ "aria-label": "关闭" }}
        okText={actionBusy ? "正在删除…" : "彻底删除"}
        okButtonProps={{
          danger: true,
          loading: actionBusy,
          disabled: !deleteTarget || confirmName !== deleteTarget.name,
        }}
        cancelText="取消"
        onOk={() => void confirmDelete()}
        destroyOnHidden
      >
        <div className="flex flex-col gap-3">
          <Alert
            type="warning"
            showIcon
            title="此操作不可恢复"
            description="将永久删除该空间下的所有本体版本、建模会话、上传材料、数据连接和实例数据，并释放空间名称。"
          />
          <Text>请输入空间名称「{deleteTarget?.name}」以确认彻底删除：</Text>
          <Input
            aria-label="确认空间名称"
            placeholder={deleteTarget?.name}
            value={confirmName}
            onChange={(event) => setConfirmName(event.target.value)}
            autoFocus
          />
          {actionError && <Alert type="error" showIcon title={actionError} />}
        </div>
      </Modal>
    </PlatformFrame>
  );
}
