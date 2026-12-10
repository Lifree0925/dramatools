import { Link, useLocation } from "react-router-dom";
import { cn } from "@/lib/utils";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { BrandMark } from "./BrandMark";
import { ThemeToggle } from "./ThemeToggle";
import {
  isNavActive,
  primaryNav,
  settingsNav,
  type NavItem,
} from "./AppNav";
import type { Theme } from "../lib/theme";

function RailLink({ item, active }: { item: NavItem; active: boolean }) {
  const Icon = item.icon;
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Link
          to={item.to}
          aria-label={item.label}
          aria-current={active ? "page" : undefined}
          className={cn(
            "flex size-10 items-center justify-center rounded-lg transition-colors focus-visible:ring-2 focus-visible:ring-(--color-rail-active)/50 focus-visible:outline-none",
            active
              ? "bg-(--color-accent)/20 text-(--color-rail-active)"
              : "text-(--color-rail-muted) hover:bg-(--color-rail-hover) hover:text-(--color-rail-hover-foreground)",
          )}
        >
          <Icon size={18} strokeWidth={1.8} />
        </Link>
      </TooltipTrigger>
      <TooltipContent side="right">{item.label}</TooltipContent>
    </Tooltip>
  );
}

export function AppRail({
  theme,
  onToggleTheme,
}: {
  theme: Theme;
  onToggleTheme: () => void;
}) {
  const { pathname } = useLocation();

  return (
    <nav
      aria-label="主导航"
      className="hidden w-14 shrink-0 flex-col items-center border-r border-(--color-rail-border) bg-(--color-rail) py-3 lg:flex"
    >
      <Link
        to="/"
        aria-label="DramaTools 工作台"
        className="flex size-9 items-center justify-center rounded-[10px] transition-transform hover:scale-105 focus-visible:ring-2 focus-visible:ring-(--color-rail-active)/60 focus-visible:outline-none"
      >
        <BrandMark size={22} />
      </Link>

      <div className="mt-6 flex flex-col gap-1">
        {primaryNav.map((item) => (
          <RailLink
            key={item.to}
            item={item}
            active={isNavActive(pathname, item.to)}
          />
        ))}
      </div>

      <div className="mt-auto flex flex-col items-center gap-1.5">
        <span className="mb-1 h-px w-6 bg-(--color-rail-border)" aria-hidden="true" />
        <ThemeToggle theme={theme} onToggle={onToggleTheme} rail />
        <RailLink
          item={settingsNav}
          active={isNavActive(pathname, settingsNav.to)}
        />
      </div>
    </nav>
  );
}
