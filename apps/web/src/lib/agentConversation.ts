import {
  createHttpTransport,
  type ConversationAttachment,
  type ConversationTransport,
} from "@opendataagent/agent-conversation";
import { modelingApi } from "../api/client";

const WORKSPACE_ENDPOINT_RE = /\/workspaces\/([^/?#]+)/;
export const MATERIAL_ATTACHMENT_PREFIX = "materials/";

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

/**
 * OntoFoundry implements the SDK's core BFF protocol plus material uploads and
 * authenticated file reads (distinguishing workspace materials from DataAgent
 * topic files by path prefix). Unsupported optional capabilities stay absent.
 */
export function createOntoFoundryConversationTransport(
  endpoint: string,
  options?: { workspaceId?: string },
): ConversationTransport {
  const transport = createHttpTransport(endpoint);
  const workspaceId = options?.workspaceId ?? workspaceIdFromEndpoint(endpoint);
  const resolveUrl = (relPath: string) => conversationFileUrl(endpoint, relPath, workspaceId);

  const custom: ConversationTransport = {
    ...transport,
    fileUrl: resolveUrl,
    async readFile(relPath: string) {
      const response = await fetch(resolveUrl(relPath), {
        credentials: "same-origin",
      });
      if (!response.ok) {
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
      const uploaded: ConversationAttachment[] = [];
      for (const file of files) {
        const material = await modelingApi.upload(workspaceId, file, uploadOptions?.signal);
        uploaded.push({
          name: material.name,
          relPath: materialRelPath(material.id, material.name),
          mediaType: file.type || undefined,
          size: material.byte_size,
        });
      }
      return uploaded;
    };
  }

  return custom;
}
