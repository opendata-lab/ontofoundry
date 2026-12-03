import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, modelingApi } from "../api/client";
import type {
  ChangeActorKind,
  ModelingSession,
  PublishIssues,
  UndoBlocker,
  UndoChangeResult,
  UnpublishedChange,
} from "../api/types";

export type ActorFilter = "all" | ChangeActorKind;

export type UndoItemError = {
  message: string;
  blockers?: UndoBlocker[];
};

export type ActiveRoute = {
  workspaceId?: string | null;
  sessionId?: string | null;
};

const PAGE_LIMIT = 50;

/**
 * Unpublished draft changes, whole-element cascading undo, and live pre-publish
 * issue checks for one modeling session (MM-02, MM-03).
 */
export function useUnpublishedChanges(
  session: ModelingSession | null,
  onSession: (value: ModelingSession) => void,
  onStale: () => void,
  route?: ActiveRoute,
) {
  const [items, setItems] = useState<UnpublishedChange[]>([]);
  const [total, setTotal] = useState(0);
  const [unfilteredTotal, setUnfilteredTotal] = useState<number | null>(null);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [loadedRevision, setLoadedRevision] = useState<number | null>(null);
  const [actorFilter, setActorFilter] = useState<ActorFilter>("all");
  const [error, setError] = useState("");
  const [itemErrors, setItemErrors] = useState<Record<string, UndoItemError>>({});
  const [publishIssues, setPublishIssues] = useState<PublishIssues | null>(null);
  const [issuesError, setIssuesError] = useState("");
  const [undoingEventId, setUndoingEventId] = useState<string | null>(null);
  const [loadingChanges, setLoadingChanges] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [loadingIssues, setLoadingIssues] = useState(false);
  const [refresh, setRefresh] = useState(0);

  const sessionRef = useRef(session);
  if (
    sessionRef.current?.id !== session?.id ||
    !sessionRef.current ||
    (session && session.revision >= sessionRef.current.revision)
  ) {
    sessionRef.current = session;
  }

  const routeWorkspaceId = route?.workspaceId !== undefined ? route.workspaceId : (session?.workspace_id ?? null);
  const routeSessionId = route?.sessionId !== undefined ? route.sessionId : (session?.id ?? null);
  const activeRouteRef = useRef({ workspaceId: routeWorkspaceId, sessionId: routeSessionId });
  activeRouteRef.current = { workspaceId: routeWorkspaceId, sessionId: routeSessionId };

  const loadedRevisionRef = useRef<number | null>(loadedRevision);
  loadedRevisionRef.current = loadedRevision;

  const onStaleRef = useRef(onStale);
  onStaleRef.current = onStale;

  const syncedRevisionRef = useRef<{ sessionId: string; revision: number } | null>(null);

  const sessionId = session?.id ?? null;
  const workspaceId = session?.workspace_id ?? null;
  const revision = session?.revision;
  const draftSha = session?.draft_sha256;

  const reload = useCallback(() => setRefresh((n) => n + 1), []);

  const recheck = useCallback(() => {
    syncedRevisionRef.current = null;
    onStaleRef.current();
    setRefresh((n) => n + 1);
  }, []);

  const syncIfSessionBehind = useCallback(
    (targetSessionId: string, pageRevision: number | undefined, requestedRevision: number | null) => {
      if (pageRevision === undefined) return;
      const currentRevision = sessionRef.current?.revision ?? requestedRevision;
      if (currentRevision === null || pageRevision <= currentRevision) return;
      const last = syncedRevisionRef.current;
      if (last && last.sessionId === targetSessionId && last.revision >= pageRevision) return;
      syncedRevisionRef.current = { sessionId: targetSessionId, revision: pageRevision };
      onStaleRef.current();
    },
    [],
  );

  useEffect(() => {
    syncedRevisionRef.current = null;
    setItemErrors({});
    setError("");
    setIssuesError("");
    setActorFilter("all");
    setUndoingEventId(null);
    setLoadedRevision(null);
    setUnfilteredTotal(null);
    setLoadingMore(false);
  }, [workspaceId, sessionId]);

  useEffect(() => {
    const synced = () => reload();
    window.addEventListener("ontofoundry:metadata-synced", synced);
    return () => window.removeEventListener("ontofoundry:metadata-synced", synced);
  }, [reload]);

  const changesGen = useRef(0);
  useEffect(() => {
    setLoadingMore(false);
    if (!sessionId || !workspaceId) {
      setItems([]);
      setTotal(0);
      setUnfilteredTotal(null);
      setNextCursor(null);
      setLoadedRevision(null);
      setLoadingChanges(false);
      return;
    }
    const gen = ++changesGen.current;
    const requestedRevision = revision ?? null;
    setLoadingChanges(true);
    setError("");
    modelingApi
      .unpublishedChanges(
        { id: sessionId, workspace_id: workspaceId },
        {
          limit: PAGE_LIMIT,
          ...(actorFilter !== "all" ? { actor_kind: actorFilter } : {}),
        },
      )
      .then((page) => {
        if (changesGen.current !== gen) return;
        setItems(page.items);
        setTotal(page.total);
        if (actorFilter === "all") {
          setUnfilteredTotal(page.total);
        }
        setNextCursor(page.next_cursor);
        setLoadedRevision(page.session_revision ?? requestedRevision);
        syncIfSessionBehind(sessionId, page.session_revision, requestedRevision);
      })
      .catch((e: unknown) => {
        if (changesGen.current !== gen) return;
        setError(e instanceof Error ? e.message : "未发布修改加载失败");
      })
      .finally(() => {
        if (changesGen.current === gen) setLoadingChanges(false);
      });
    return () => {
      changesGen.current += 1;
    };
  }, [sessionId, workspaceId, revision, draftSha, actorFilter, refresh, syncIfSessionBehind]);

  // Keep unfiltered total (including staged instances) accurate even while filtered by actor.
  const unfilteredGen = useRef(0);
  useEffect(() => {
    if (!sessionId || !workspaceId || actorFilter === "all") return;
    const gen = ++unfilteredGen.current;
    const requestedRevision = revision ?? null;
    modelingApi
      .unpublishedChanges({ id: sessionId, workspace_id: workspaceId }, { limit: 1 })
      .then((page) => {
        if (unfilteredGen.current !== gen) return;
        setUnfilteredTotal(page.total);
        syncIfSessionBehind(sessionId, page.session_revision, requestedRevision);
      })
      .catch(() => {
        // Keep last known unfiltered total when the count probe fails.
      });
    return () => {
      unfilteredGen.current += 1;
    };
  }, [sessionId, workspaceId, revision, draftSha, actorFilter, refresh, syncIfSessionBehind]);

  const issuesGen = useRef(0);
  useEffect(() => {
    if (!sessionId || !workspaceId) {
      setPublishIssues(null);
      setLoadingIssues(false);
      return;
    }
    const gen = ++issuesGen.current;
    setLoadingIssues(true);
    setIssuesError("");
    modelingApi
      .publishIssues({ id: sessionId, workspace_id: workspaceId })
      .then((result) => {
        if (issuesGen.current !== gen) return;
        setPublishIssues(result);
      })
      .catch((e: unknown) => {
        if (issuesGen.current !== gen) return;
        setIssuesError(e instanceof Error ? e.message : "发布前问题检查失败");
      })
      .finally(() => {
        if (issuesGen.current === gen) setLoadingIssues(false);
      });
    return () => {
      issuesGen.current += 1;
    };
  }, [sessionId, workspaceId, revision, draftSha, refresh]);

  const loadMore = useCallback(async () => {
    if (!sessionId || !workspaceId || !nextCursor || loadingChanges || loadingMore) return;
    const gen = changesGen.current;
    const baseRevision = loadedRevisionRef.current;
    setLoadingMore(true);
    setError("");
    try {
      const page = await modelingApi.unpublishedChanges(
        { id: sessionId, workspace_id: workspaceId },
        {
          limit: PAGE_LIMIT,
          cursor: nextCursor,
          ...(actorFilter !== "all" ? { actor_kind: actorFilter } : {}),
        },
      );
      if (changesGen.current !== gen) return;
      if (
        page.session_revision !== undefined &&
        baseRevision !== null &&
        page.session_revision !== baseRevision
      ) {
        onStale();
        reload();
        return;
      }
      setItems((prev) => [...prev, ...page.items]);
      setTotal(page.total);
      if (actorFilter === "all") {
        setUnfilteredTotal(page.total);
      }
      setNextCursor(page.next_cursor);
    } catch (e: unknown) {
      if (changesGen.current !== gen) return;
      setError(e instanceof Error ? e.message : "加载更多修改失败");
    } finally {
      if (changesGen.current === gen) setLoadingMore(false);
    }
  }, [sessionId, workspaceId, nextCursor, loadingChanges, loadingMore, actorFilter, onStale, reload]);

  const undo = useCallback(
    async (change: UnpublishedChange): Promise<UndoChangeResult | null> => {
      const current = sessionRef.current;
      if (!current || !change.undo_event_id) return null;
      const originWorkspaceId = current.workspace_id;
      const originSessionId = current.id;
      const isSameSession = () =>
        activeRouteRef.current.workspaceId === originWorkspaceId &&
        activeRouteRef.current.sessionId === originSessionId;
      // Bind undo to the exact session revision that generated the rendered
      // detail and cascade count; stale revisions are rejected with 409.
      const expectedRevision = loadedRevisionRef.current ?? current.revision;
      setUndoingEventId(change.undo_event_id);
      setError("");
      setItemErrors((prev) => {
        if (!(change.target_id in prev)) return prev;
        const next = { ...prev };
        delete next[change.target_id];
        return next;
      });
      try {
        const result = await modelingApi.undoUnpublishedChange(
          { id: originSessionId, workspace_id: originWorkspaceId, revision: expectedRevision },
          change.undo_event_id,
        );
        if (!isSameSession()) return null;
        sessionRef.current = result.session;
        onSession(result.session);
        reload();
        return result;
      } catch (e: unknown) {
        if (!isSameSession()) return null;
        if (e instanceof ApiError) {
          const message =
            e.code === "SESSION_REVISION_CHANGED"
              ? "内容已更新，请确认后再撤销"
              : e.message;
          setItemErrors((prev) => ({
            ...prev,
            [change.target_id]: {
              message,
              blockers: e.blockers.length ? e.blockers : undefined,
            },
          }));
          if (e.status === 409 || e.status === 422) {
            if (e.code !== "UNDO_BLOCKED") {
              onStale();
              reload();
            }
          }
        } else {
          setItemErrors((prev) => ({
            ...prev,
            [change.target_id]: {
              message: e instanceof Error ? e.message : "撤销失败",
            },
          }));
        }
        return null;
      } finally {
        if (isSameSession()) setUndoingEventId(null);
      }
    },
    [onSession, onStale, reload],
  );

  return {
    items,
    total,
    unfilteredTotal,
    loadedRevision,
    nextCursor,
    actorFilter,
    setActorFilter,
    error,
    itemErrors,
    publishIssues,
    issuesError,
    undoingEventId,
    busy: undoingEventId !== null,
    loading: loadingChanges,
    loadingMore,
    issuesLoading: loadingIssues,
    reload,
    recheck,
    loadMore,
    undo,
  };
}

export type UnpublishedChangesState = ReturnType<typeof useUnpublishedChanges>;
