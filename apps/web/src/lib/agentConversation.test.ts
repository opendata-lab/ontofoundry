import { afterEach, describe, expect, it, vi } from "vitest";
import {
  createOntoFoundryConversationTransport,
  materialIdFromRelPath,
  materialRelPath,
} from "./agentConversation";

afterEach(() => vi.unstubAllGlobals());

describe("OntoFoundry conversation transport", () => {
  it("reads DataAgent topic files through the conversation files proxy", async () => {
    const fetch = vi.fn().mockResolvedValue(
      new Response("report", {
        status: 200,
        headers: { "Content-Type": "text/plain" },
      }),
    );
    vi.stubGlobal("fetch", fetch);

    const transport = createOntoFoundryConversationTransport(
      "/api/v1/workspaces/w-1/sessions/s-1/agent-conversation/",
    );
    const blob = await transport.readFile?.("output/季度 报告.txt");

    expect(await blob?.text()).toBe("report");
    expect(fetch).toHaveBeenCalledWith(
      "/api/v1/workspaces/w-1/sessions/s-1/agent-conversation/files/output/%E5%AD%A3%E5%BA%A6%20%E6%8A%A5%E5%91%8A.txt",
      { credentials: "same-origin" },
    );
  });

  it("distinguishes workspace material paths from DataAgent files in readFile and fileUrl", async () => {
    const fetch = vi.fn().mockResolvedValue(
      new Response("# 采购规范", {
        status: 200,
        headers: { "Content-Type": "text/markdown" },
      }),
    );
    vi.stubGlobal("fetch", fetch);

    const transport = createOntoFoundryConversationTransport(
      "/api/v1/workspaces/w-1/sessions/s-1/agent-conversation",
    );

    expect(transport.fileUrl("materials/mat-42/采购规范.md")).toBe(
      "/api/v1/workspaces/w-1/materials/mat-42",
    );
    expect(transport.fileUrl("materials/mat-42")).toBe(
      "/api/v1/workspaces/w-1/materials/mat-42",
    );
    expect(transport.fileUrl("artifacts/summary.md")).toBe(
      "/api/v1/workspaces/w-1/sessions/s-1/agent-conversation/files/artifacts/summary.md",
    );

    const blob = await transport.readFile?.("materials/mat-42/采购规范.md");
    expect(await blob?.text()).toBe("# 采购规范");
    expect(fetch).toHaveBeenCalledWith(
      "/api/v1/workspaces/w-1/materials/mat-42",
      { credentials: "same-origin" },
    );
  });

  it("uploads files through the workspace materials API and returns material attachment refs", async () => {
    const fetch = vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          id: "mat-99",
          name: "星河采购说明.md",
          origin: "upload",
          sha256: "a".repeat(64),
          byte_size: 18,
          chunk_count: 1,
          created_at: "2026-12-01T00:00:00Z",
        }),
        { status: 201, headers: { "Content-Type": "application/json" } },
      ),
    );
    vi.stubGlobal("fetch", fetch);

    const transport = createOntoFoundryConversationTransport(
      "/api/v1/workspaces/w-1/sessions/s-1/agent-conversation",
    );
    const file = new File(["# 采购说明"], "星河采购说明.md", { type: "text/markdown" });
    const attachments = await transport.uploadFiles?.([file]);

    expect(attachments).toEqual([
      {
        name: "星河采购说明.md",
        relPath: "materials/mat-99/星河采购说明.md",
        mediaType: "text/markdown",
        size: 18,
      },
    ]);
    expect(fetch).toHaveBeenCalledWith(
      "/api/v1/workspaces/w-1/materials?name=%E6%98%9F%E6%B2%B3%E9%87%87%E8%B4%AD%E8%AF%B4%E6%98%8E.md",
      expect.objectContaining({ method: "POST", body: file }),
    );
  });

  it("rejects traversal segments in materialIdFromRelPath and formats materialRelPath", () => {
    expect(materialIdFromRelPath("materials/mat-1/doc.md")).toBe("mat-1");
    expect(materialIdFromRelPath("/materials/mat-1")).toBe("mat-1");
    expect(materialIdFromRelPath("materials/../secret")).toBeNull();
    expect(materialIdFromRelPath("output/report.txt")).toBeNull();
    expect(materialRelPath("mat-1", "dir/spec.md")).toBe("materials/mat-1/spec.md");
  });

  it("does not advertise unsupported optional capabilities", () => {
    const wsTransport = createOntoFoundryConversationTransport(
      "/api/v1/workspaces/w-1/sessions/s-1/agent-conversation",
    );
    expect(wsTransport.uploadFiles).toBeTypeOf("function");
    expect(wsTransport.setPermissionMode).toBeUndefined();
    expect(wsTransport.submitFeedback).toBeUndefined();
    expect(wsTransport.executeSql).toBeUndefined();

    const genericTransport = createOntoFoundryConversationTransport("/api/conversations/c-1");
    expect(genericTransport.uploadFiles).toBeUndefined();
  });
});
