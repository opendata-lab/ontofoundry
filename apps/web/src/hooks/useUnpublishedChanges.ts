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

const PAGE_LIMIT = 50;

/**
 * Unpublished draft changes, whole-element cascading undo, and live pre-publish
 * issue checks for one modeling session (MM-02, MM-03).
 */
export function useUnpublishedChanges(
  session: ModelingSession | null,
  onSession: (value: ModelingSession) => void,
  onStale: () => void,
) {
  const [items, setItems] = useState<UnpublishedChange[]>([]);
  const [total, setTotal] = useState(0);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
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

  const sessionId = session?.id ?? null;
  const workspaceId = session?.workspace_id ?? null;
  const revision = session?.revision;
  const draftSha = session?.draft_sha256;

  const reload = useCallback(() => setRefresh((n) => n + 1), []);

  useEffect(() => {
    setItemErrors({});
    setError("");
    setIssuesError("");
    setActorFilter("all");
  }, [sessionId]);

  useEffect(() => {
    const synced = () => reload();
    window.addEventListener("ontofoundry:metadata-synced", synced);
    return () => window.removeEventListener("ontofoundry:metadata-synced", synced);
  }, [reload]);

  const changesGen = useRef(0);
  useEffect(() => {
    if (!sessionId || !workspaceId) {
      setItems([]);
      setTotal(0);
      setNextCursor(null);
      setLoadingChanges(false);
      return;
    }
    const gen = ++changesGen.current;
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
        setNextCursor(page.next_cursor);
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
  }, [sessionId, workspaceId, revision, draftSha, actorFilter, refresh]);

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
      setItems((prev) => [...prev, ...page.items]);
      setTotal(page.total);
      setNextCursor(page.next_cursor);
    } catch (e: unknown) {
      if (changesGen.current !== gen) return;
      setError(e instanceof Error ? e.message : "加载更多修改失败");
    } finally {
      if (changesGen.current === gen) setLoadingMore(false);
    }
  }, [sessionId, workspaceId, nextCursor, loadingChanges, loadingMore, actorFilter]);

  const undo = useCallback(
    async (change: UnpublishedChange): Promise<UndoChangeResult | null> => {
      const current = sessionRef.current;
      if (!current || !change.undo_event_id) return null;
      setUndoingEventId(change.undo_event_id);
      setError("");
      setItemErrors((prev) => {
        if (!(change.target_id in prev)) return prev;
        const next = { ...prev };
        delete next[change.target_id];
        return next;
      });
      try {
        const result = await modelingApi.undoUnpublishedChange(current, change.undo_event_id);
        sessionRef.current = result.session;
        onSession(result.session);
        reload();
        return result;
      } catch (e: unknown) {
        if (e instanceof ApiError) {
          const message =
            e.code === "SESSION_REVISION_CHANGED"
              ? "草稿已更新，请重新确认"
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
        setUndoingEventId(null);
      }
    },
    [onSession, onStale, reload],
  );

  return {
    items,
    total,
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
    loadMore,
    undo,
  };
}

export type UnpublishedChangesState = ReturnType<typeof useUnpublishedChanges>;
