import { Tooltip } from "antd";
import { Info } from "lucide-react";

/**
 * Secondary explanation kept out of the way: an info icon beside a title that
 * shows the text on hover or focus. Use it for background a daily user rarely
 * needs; keep warnings, state and next steps visible instead.
 */
export function InfoTip({ text }: { text: string }) {
  return (
    <Tooltip title={text}>
      <span
        tabIndex={0}
        role="img"
        aria-label={text}
        className="inline-flex cursor-help items-center align-middle text-subtle hover:text-muted"
      >
        <Info className="size-icon-sm" aria-hidden="true" />
      </span>
    </Tooltip>
  );
}
