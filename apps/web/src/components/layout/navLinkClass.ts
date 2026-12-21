/** Sidebar link look shared by the workspace and account navigation. */
export function navLinkClass(isActive: boolean) {
  return `app-nav-link flex min-h-nav-item items-center gap-2.5 rounded-sm px-2.5 text-sm transition-colors ${isActive ? "bg-surface font-semibold text-accent shadow-nav-active hover:text-accent" : "text-ink-2 hover:bg-nav-hover hover:text-ink"}`;
}
