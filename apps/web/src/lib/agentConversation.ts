import {
  createHttpTransport,
  type ConversationAttachment,
  type ConversationSnapshot,
  type ConversationTransport,
} from "@opendataagent/agent-conversation";
import { modelingApi } from "../api/client";

const WORKSPACE_ENDPOINT_RE = /\/workspaces\/([^/?#]+)/;
export const MATERIAL_ATTACHMENT_PREFIX = "materials/";

export type OntoFoundryTransportOptions = {
  workspaceId?: string;
  /** Returns true while this transport still belongs to the active conversation session. */
  isActive?: () => boolean;
  /** Registers an in-flight upload AbortController cancelled when the user switches sessions. */
  registerUpload?: (controller: AbortController) => () => void;
};

type RawAttachment = ConversationAttachment & {
  deleted?: boolean;
  status?: string;
  exists?: boolean;
  available?: boolean;
};

function isDeletedAttachment(att: RawAttachment): boolean {
  return (
    att.deleted === true ||
    att.status === "deleted" ||
    att.exists === false ||
    att.available === false
  );
}

function withDeletedLabel(name: string): string {
  if (!name) return "已删除附件";
  return name.includes("已删除") ? name : `${name}（已删除）`;
}

function workspaceIdFromEndpoint(endpoint: string): string | null {
  const match = endpoint.match(WORKSPACE_ENDPOINT_RE);
  if (!match?.[1]) return null;
  try {
    return decodeURIComponent(match[1]);
  } catch {
    return match[1];
  }
}

/** Extract material ID from `materials/<id>` or `materials/<id>/<filename>`. */
export function materialIdFromRelPath(relPath: string): string | null {
  const normalized = relPath.replace(/^\/+/, "");
  if (!normalized.startsWith(MATERIAL_ATTACHMENT_PREFIX)) return null;
  const rest = normalized.slice(MATERIAL_ATTACHMENT_PREFIX.length);
  const [rawId] = rest.split("/");
  if (!rawId || rawId === "." || rawId === "..") return null;
  try {
    return decodeURIComponent(rawId);
  } catch {
    return rawId;
  }
}

/** Build the attachment relPath carrying both the material prefix/id and file extension for SDK preview. */
export function materialRelPath(materialId: string, filename: string): string {
  const cleanName = filename.replace(/^\/+/, "").split("/").pop() || materialId;
  return `${MATERIAL_ATTACHMENT_PREFIX}${encodeURIComponent(materialId)}/${cleanName}`;
}

function conversationFileUrl(endpoint: string, relPath: string, workspaceId: string | null): string {
  const materialId = materialIdFromRelPath(relPath);
  if (materialId && workspaceId) {
    return `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/materials/${encodeURIComponent(materialId)}`;
  }
  const base = endpoint.replace(/\/$/, "");
  const path = relPath
    .replace(/^\/+/, "")
    .split("/")
    .map(encodeURIComponent)
    .join("/");
  return `${base}/files/${path}`;
}

function normalizeSnapshot(
  snapshot: ConversationSnapshot,
  deletedRelPaths: Set<string>,
): ConversationSnapshot {
  deletedRelPaths.clear();
  const messages = (snapshot.messages ?? []).map((msg) => {
    const rawAttachments = (msg as { attachments?: RawAttachment[] }).attachments;
    if (!Array.isArray(rawAttachments) || rawAttachments.length === 0) return msg;
    const attachments = rawAttachments.map((att) => {
      if (!isDeletedAttachment(att)) return att;
      if (att.relPath) deletedRelPaths.add(att.relPath);
      return {
        ...att,
        name: withDeletedLabel(att.name),
      };
    });
    return { ...msg, attachments };
  });
  return { ...snapshot, messages };
}

/**
 * OntoFoundry implements the SDK's core BFF protocol plus material uploads and
 * authenticated file reads (distinguishing workspace materials from DataAgent
 * topic files by path prefix). Unsupported optional capabilities stay absent.
 */
export function createOntoFoundryConversationTransport(
  endpoint: string,
  options?: OntoFoundryTransportOptions,
): ConversationTransport {
  const transport = createHttpTransport(endpoint);
  const workspaceId = options?.workspaceId ?? workspaceIdFromEndpoint(endpoint);
  const resolveUrl = (relPath: string) => conversationFileUrl(endpoint, relPath, workspaceId);
  const deletedRelPaths = new Set<string>();

  const custom: ConversationTransport = {
    ...transport,
    fileUrl: resolveUrl,
    async loadConversation() {
      const snapshot = await transport.loadConversation();
      return normalizeSnapshot(snapshot, deletedRelPaths);
    },
    async readFile(relPath: string) {
      if (deletedRelPaths.has(relPath)) {
        throw new Error("材料已删除");
      }
      const response = await fetch(resolveUrl(relPath), {
        credentials: "same-origin",
      });
      if (!response.ok) {
        if (response.status === 404 && materialIdFromRelPath(relPath)) {
          throw new Error("材料已删除");
        }
        throw new Error(`附件读取失败（HTTP ${response.status}）`);
      }
      return response.blob();
    },
  };

  if (workspaceId) {
    custom.uploadFiles = async (
      files: File[],
      uploadOptions?: { signal?: AbortSignal },
    ): Promise<ConversationAttachment[]> => {
      const stillActive = () => (options?.isActive ? options.isActive() : true);
      if (!stillActive()) return [];
      const controller = new AbortController();
      const onExternalAbort = () => controller.abort();
      if (uploadOptions?.signal) {
        if (uploadOptions.signal.aborted) controller.abort();
        else uploadOptions.signal.addEventListener("abort", onExternalAbort, { once: true });
      }
      const unregister = options?.registerUpload?.(controller);
      try {
        const uploaded: ConversationAttachment[] = [];
        for (const file of files) {
          if (!stillActive()) return [];
          const material = await modelingApi.upload(workspaceId, file, controller.signal);
          if (!stillActive()) return [];
          uploaded.push({
            name: material.name,
            relPath: materialRelPath(material.id, material.name),
            mediaType: file.type || undefined,
            size: material.byte_size,
          });
        }
        return stillActive() ? uploaded : [];
      } catch (err) {
        // Discard silently when aborted because the user switched to another session.
        if (!stillActive()) return [];
        throw err;
      } finally {
        unregister?.();
        uploadOptions?.signal?.removeEventListener("abort", onExternalAbort);
      }
    };
  }

  return custom;
}
