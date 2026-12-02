import { createContext, useContext, useLayoutEffect } from "react";

export type PageTabMeta = { title?: string; dirty?: boolean; busy?: boolean };
export const PageTabContext = createContext<{
  active: boolean;
  update: (meta: PageTabMeta) => void;
  updateElement?: (meta: PageTabMeta) => void;
  /** Updates only this tab's address; syncs the browser URL only when this tab is active. */
  replaceHref?: (href: string) => void;
  /** Closes this page's tab without asking; the page has already discarded its edits. */
  close?: () => void;
} | null>(null);

export function usePageActive() {
  return useContext(PageTabContext)?.active ?? true;
}

export function usePageTab({
  title,
  dirty = false,
  busy = false,
}: PageTabMeta) {
  const update = useContext(PageTabContext)?.update;
  useLayoutEffect(() => {
    update?.({ title, dirty, busy });
  }, [update, title, dirty, busy]);
}
