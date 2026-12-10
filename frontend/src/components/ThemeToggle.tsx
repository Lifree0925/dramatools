import { Moon, Sun } from "lucide-react";
import { cn } from "@/lib/utils";
import type { Theme } from "../lib/theme";

export function ThemeToggle({
  theme,
  onToggle,
  rail = false,
  className,
}: {
  theme: Theme;
  onToggle: () => void;
  rail?: boolean;
  className?: string;
}) {
  const label = theme === "dark" ? "切换到浅色主题" : "切换到深色主题";
  return (
    <button
      type="button"
      onClick={onToggle}
      aria-label={label}
      aria-pressed={theme === "dark"}
      className={cn(
        "inline-flex size-8 shrink-0 items-center justify-center rounded-lg transition-colors focus-visible:ring-2 focus-visible:ring-(--color-accent)/40 focus-visible:outline-none",
        rail
          ? "text-(--color-rail-muted) hover:bg-(--color-rail-hover) hover:text-(--color-rail-hover-foreground)"
          : "text-(--color-muted) hover:bg-(--color-panel) hover:text-(--color-text)",
        className,
      )}
    >
      {theme === "dark" ? (
        <Sun size={16} aria-hidden="true" />
      ) : (
        <Moon size={16} aria-hidden="true" />
      )}
    </button>
  );
}
