import type { ReactNode } from "react";

/** Marks a ProForm field label with an amber dot when modified from the loaded baseline. */
export function DirtyFieldLabel({ label, dirty = false }: { label: ReactNode; dirty?: boolean }) {
  return (
    <span className="inline-flex items-center gap-1.5">
      {dirty && <span className="of-dirty-dot" aria-hidden="true" />}
      <span>{label}</span>
    </span>
  );
}

/** Semantic status pill styled solely through tokens.css classes (no inline styles or Tag color). */
export function StatusPill({
  tone = "neutral",
  dot = false,
  children,
  className = "",
  role,
}: {
  tone?: "neutral" | "success" | "warning" | "accent" | "danger";
  dot?: boolean;
  children: ReactNode;
  className?: string;
  role?: "status";
}) {
  const toneClass =
    tone === "success"
      ? "of-status-pill-success"
      : tone === "warning"
        ? "of-status-pill-warning"
        : tone === "accent"
          ? "of-status-pill-accent"
          : tone === "danger"
            ? "of-status-pill-danger"
            : "";
  return (
    <span role={role} className={`of-status-pill ${toneClass} ${className}`.trim()}>
      {dot && <span className="of-dirty-dot" aria-hidden="true" />}
      {children}
    </span>
  );
}
