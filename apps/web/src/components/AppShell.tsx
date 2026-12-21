import { definitionReads } from "../api/definitionReads";
import {
  Box,
  Database,
  Info,
  MessageSquareText,
  Network,
  Search,
  Settings,
  Sparkles,
  PanelLeftClose,
  PanelLeftOpen,
  ChevronDown,
  Globe,
  Plug,
} from "lucide-react";
import {
  NavLink,
  useParams,
  Link,
  useLocation,
  useNavigate,
  Navigate,
} from "react-router-dom";
import { Button, Dropdown, Tag, Tooltip } from "antd";
import { useCallback, useEffect, useState } from "react";
import { ApiError, api } from "../api/client";
import type { User, Workspace } from "../api/types";
import { WorkspaceContextProvider } from "../hooks/useWorkspaceContext";
import { getWorkspacePermissions } from "../hooks/useWorkspacePermissions";
import { usePersonalSession } from "../hooks/usePersonalSession";
import { OntologySearchDialog } from "./OntologySearchDialog";
import { WorkspaceTabs } from "./WorkspaceTabs";
import { Brand } from "./Brand";
import { ErrorSurface, LoadingSurface } from "./AsyncState";
import { NoAccessResult } from "./NoAccessResult";
import { PlatformFrame } from "./PlatformFrame";
import { UserMenu } from "./UserMenu";
import { ApplicationFrame, DirectoryFrame, navLinkClass } from "./layout";

type NavItem = {
  to: string;
  label: string;
  icon: typeof Network;
  manageOnly?: boolean;
};

type NavEntry =
  | { kind: "group"; group: string; items: NavItem[] }
  | { kind: "item"; item: NavItem };

// Follow the workflow: inspect, build and publish; connect data before mapping.
const navigation: NavEntry[] = [
  {
    kind: "group",
    group: "本体管理",
    items: [
      { to: "view", label: "本体视图", icon: Network },
      { to: "objects", label: "本体对象", icon: Box },
      { to: "builder", label: "本体构建", icon: Sparkles },
      { to: "feedback", label: "用户反馈", icon: MessageSquareText, manageOnly: true },
    ],
  },
  {
    kind: "group",
    group: "数据管理",
    items: [
      { to: "connections", label: "数据连接", icon: Plug },
      { to: "mappings", label: "数据管理", icon: Database },
    ],
  },
  // Single-page entry sits directly after grouped sections with no group heading (2026-11-13 rule).
  {
    kind: "item",
    item: { to: "settings", label: "空间设置", icon: Settings, manageOnly: true },
  },
];

export function AppShell() {
  const { workspaceId = "" } = useParams();
  const location = useLocation();
  const [workspace, setWorkspace] = useState<Workspace | null>(null);
  const [user, setUser] = useState<User | null>(null);
  const [error, setError] = useState("");
  const [accessDenied, setAccessDenied] = useState(false);
  const [collapsed, setCollapsed] = useState(false);
  const [searching, setSearching] = useState(false);
  const load = useCallback(() => {
    setError("");
    setAccessDenied(false);
    void Promise.allSettled([api.workspace(workspaceId), api.me()]).then(
      ([wsResult, meResult]) => {
        if (meResult.status === "fulfilled") setUser(meResult.value);
        if (wsResult.status === "rejected") {
          const reason = wsResult.reason;
          if (reason instanceof ApiError && (reason.status === 403 || reason.status === 404)) {
            setAccessDenied(true);
            return;
          }
          setError(reason instanceof Error ? reason.message : "加载工作空间失败");
          return;
        }
        if (meResult.status === "rejected") {
          const reason = meResult.reason;
          setError(reason instanceof Error ? reason.message : "加载用户信息失败");
          return;
        }
        const w = wsResult.value;
        const u = meResult.value;
        definitionReads.authorize(
          u.id,
          w.id,
          [w.role, w.visibility, w.is_public, u.is_platform_admin].join(":"),
        );
        setWorkspace(w);
      },
    );
  }, [workspaceId]);
  useEffect(load, [load]);
  useEffect(() => {
    window.addEventListener("focus", load);
    return () => window.removeEventListener("focus", load);
  }, [load]);
  useEffect(() => {
    const minimumWidth = parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--app-min-width"));
    if (!minimumWidth) return;
    const fit = () =>
      document.documentElement.style.setProperty(
        "--app-scale",
        String(Math.min(1, window.innerWidth / minimumWidth)),
      );
    fit();
    window.addEventListener("resize", fit);
    return () => window.removeEventListener("resize", fit);
  }, []);
  const openSearch = useCallback(() => setSearching(true), []);
  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key === "k") {
        e.preventDefault();
        openSearch();
      }
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [openSearch]);
  const permissions = workspace && user ? getWorkspacePermissions(workspace, user) : null;
  const personalSession = usePersonalSession(
    workspace?.id ?? "",
    !!workspace && workspace.id === workspaceId && !!permissions?.canEdit,
  );
  const pendingBuilderCount = personalSession?.unpublished_change_count ?? 0;
  if (accessDenied) {
    const content = <NoAccessResult subtitle="该工作空间不存在，或你不是该私有空间的成员。" />;
    if (user) return <PlatformFrame user={user}>{content}</PlatformFrame>;
    return (
      <DirectoryFrame header={<Link to="/"><Brand /></Link>}>
        {content}
      </DirectoryFrame>
    );
  }
  if (error) return <ErrorSurface message={error} retry={load} />;
  if (location.pathname.replace(/\/$/, "") === `/workspaces/${workspaceId}`)
    return <Navigate to={`/workspaces/${workspaceId}/view`} replace />;
  if (!workspace || workspace.id !== workspaceId || !user || !permissions)
    return <LoadingSurface label="正在读取工作空间…" />;
  const renderNavLink = ({ to, label, icon: Icon }: NavItem) => {
    const badgeCount = to === "builder" ? pendingBuilderCount : 0;
    return (
      <NavLink
        key={to}
        to={`/workspaces/${workspaceId}/${to}`}
        title={collapsed ? (badgeCount > 0 ? `${label}（${badgeCount} 项待发布）` : label) : undefined}
        className={({ isActive }) => navLinkClass(isActive)}
      >
        <Icon className="size-icon-sm flex-none" />
        {!collapsed && <span className="min-w-0 flex-1 truncate">{label}</span>}
        {!collapsed && badgeCount > 0 && (
          <span
            aria-label={`${badgeCount} 项待发布`}
            className="ml-auto inline-flex min-w-5 items-center justify-center rounded-full border border-warning-border bg-warning-soft px-1.5 py-0.5 font-mono text-2xs leading-none font-semibold text-warning"
          >
            {badgeCount}
          </span>
        )}
      </NavLink>
    );
  };
  return (
    <ApplicationFrame
      collapsed={collapsed}
      header={
        <>
          <div className="flex min-w-0 items-center gap-6">
            <Link to="/" className="flex shrink-0 items-center text-inherit">
              <Brand />
            </Link>
            <button
              type="button"
              aria-label="搜索本体"
              onClick={openSearch}
              className="flex h-8 w-app-search-trigger max-w-full cursor-pointer items-center gap-2 rounded-sm border border-rule bg-rail px-2.5 text-sm text-muted transition-colors hover:border-rule-strong hover:text-ink-2"
            >
              <Search className="size-icon-sm flex-none text-subtle" />
              <span className="min-w-0 flex-1 truncate text-left">搜索实体、表名、关系或指标…</span>
              <kbd className="rounded-xs border border-rule-soft bg-surface px-1.5 py-0.5 font-mono text-2xs leading-tight text-muted">
                ⌘K
              </kbd>
            </button>
          </div>
          <div className="flex shrink-0 items-center gap-4 text-xs">
            <span className="inline-flex items-center gap-1.5 whitespace-nowrap text-muted">
              <span>工作空间：</span>
              <span className="font-semibold text-ink">{workspace.name}</span>
              {workspace.current_version !== null && (
                <span className="font-semibold text-success">v{workspace.current_version}</span>
              )}
            </span>
            <UserMenu user={user} />
          </div>
        </>
      }
      sidebar={
        <>
          <WorkspaceSwitcher workspace={workspace} collapsed={collapsed} />
          <nav aria-label="工作空间导航" className="flex flex-col gap-3">
            {navigation.map((entry) => {
              if (entry.kind === "item") {
                if (entry.item.manageOnly && !permissions.canManage) return null;
                return (
                  <div
                    className="flex flex-col gap-0.5 [&+&]:border-t [&+&]:border-rule-soft [&+&]:pt-2.5"
                    key={entry.item.to}
                  >
                    {renderNavLink(entry.item)}
                  </div>
                );
              }
              const visible = entry.items.filter((n) =>
                n.manageOnly ? permissions.canManage : true,
              );
              if (!visible.length) return null;
              return (
                <div
                  className="flex flex-col gap-0.5 [&+&]:border-t [&+&]:border-rule-soft [&+&]:pt-2.5"
                  key={entry.group}
                  role="group"
                  aria-label={entry.group}
                >
                  {!collapsed && (
                    <h2 className="m-0 px-2.5 pb-1 text-2xs font-medium tracking-wide text-muted">
                      {entry.group}
                    </h2>
                  )}
                  {visible.map(renderNavLink)}
                </div>
              );
            })}
          </nav>
          <div className="mt-auto flex justify-center border-t border-rule-soft pt-2.5">
            <Button
              type="text"
              size="small"
              className="text-xs text-muted"
              onClick={() => setCollapsed(!collapsed)}
              aria-label={collapsed ? "展开导航" : "收起导航"}
              icon={collapsed ? <PanelLeftOpen className="size-icon-sm" /> : <PanelLeftClose className="size-icon-sm" />}
            >
              {!collapsed && "收起导航"}
            </Button>
          </div>
        </>
      }
    >
      <WorkspaceContextProvider.Provider value={{ workspace, user, refresh: load }}>
        <div className="flex h-full min-h-0 flex-col">
          {permissions.readOnlyBanner && (
            <div
              role="status"
              className="flex shrink-0 items-center gap-2 border-b border-rule bg-accent-soft px-5 py-2 text-xs text-ink-2"
            >
              <Info size={14} className="shrink-0 text-accent" aria-hidden="true" />
              <span>{permissions.readOnlyBanner}</span>
            </div>
          )}
          <div className="flex min-h-0 flex-1 flex-col">
            <WorkspaceTabs key={`${user.id}:${workspaceId}`} workspaceId={workspaceId} userId={user.id} />
          </div>
        </div>
      </WorkspaceContextProvider.Provider>
      <OntologySearchDialog workspaceId={workspaceId} open={searching} onClose={() => setSearching(false)} />
    </ApplicationFrame>
  );
}

/** Sidebar-top switcher: lists the workspaces this user can read, loaded on open. */
function WorkspaceSwitcher({ workspace, collapsed }: { workspace: Workspace; collapsed: boolean }) {
  const navigate = useNavigate();
  const [items, setItems] = useState<Workspace[] | null>(null);
  const [failed, setFailed] = useState(false);
  const load = (open: boolean) => {
    if (!open || items) return;
    setFailed(false);
    api.workspaces().then((r) => setItems(r.items)).catch(() => setFailed(true));
  };
  const menuItems = [
    ...(items ?? []).map((w) => ({
      key: w.id,
      label: (
        <span className="flex items-center gap-2">
          <span className={w.id === workspace.id ? "font-semibold text-accent" : undefined}>{w.name}</span>
          {w.is_public && <Tag className="m-0 border-0 bg-accent-soft text-accent">公开</Tag>}
        </span>
      ),
    })),
    ...(items === null ? [{ key: "__loading", label: failed ? "读取失败，请重试" : "正在读取…", disabled: true }] : []),
    { type: "divider" as const },
    { key: "__all", label: "全部工作空间" },
  ];
  const trigger = (
    <Button
      type="default"
      aria-label={`切换工作空间（当前：${workspace.name}）`}
      className={`flex h-8 w-full items-center gap-2 rounded-sm border-rule bg-surface text-sm text-ink shadow-panel hover:border-rule-strong ${collapsed ? "justify-center px-0" : "justify-start px-2.5"}`}
    >
      <Globe className="size-icon-sm flex-none text-accent" />
      {!collapsed && <span className="min-w-0 flex-1 truncate text-left font-medium">{workspace.name}</span>}
      {!collapsed && <ChevronDown className="size-icon-sm flex-none text-muted" />}
    </Button>
  );
  return (
    <div className="mb-3 pb-1">
      <Dropdown
        trigger={["click"]}
        onOpenChange={load}
        menu={{
          items: menuItems,
          selectedKeys: [workspace.id],
          onClick: ({ key }) => navigate(key === "__all" ? "/" : `/workspaces/${key}/view`),
        }}
      >
        {collapsed ? <Tooltip title={workspace.name} placement="right">{trigger}</Tooltip> : trigger}
      </Dropdown>
    </div>
  );
}
