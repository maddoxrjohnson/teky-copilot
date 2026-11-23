"use client";

import { MonitorIcon, MoonIcon, SunIcon } from "lucide-react";

import { useTheme } from "@/lib/theme";
import { THEMES, type Theme } from "@/lib/theme-script";
import { cn } from "@/lib/utils";

const OPTIONS: Record<Theme, { label: string; Icon: typeof SunIcon }> = {
  system: { label: "System", Icon: MonitorIcon },
  light: { label: "Light", Icon: SunIcon },
  dark: { label: "Dark", Icon: MoonIcon },
};

export function ThemeToggle({ className }: { className?: string }) {
  const [theme, setTheme] = useTheme();

  return (
    <div
      role="radiogroup"
      aria-label="Theme"
      className={cn("inline-flex items-center rounded-full border p-0.5", className)}
    >
      {THEMES.map((value) => {
        const { label, Icon } = OPTIONS[value];
        return (
          <label
            key={value}
            title={label}
            className="text-muted-foreground has-checked:bg-accent has-checked:text-accent-foreground has-focus-visible:ring-ring/50 hover:text-foreground relative rounded-full p-1.5 has-focus-visible:ring-3 forced-colors:has-checked:outline-2 forced-colors:has-checked:outline-[Highlight]"
          >
            <input
              type="radio"
              name="theme"
              value={value}
              checked={theme === value}
              onChange={() => setTheme(value)}
              aria-label={label}
              className="absolute inset-0 cursor-pointer appearance-none rounded-full opacity-0"
            />
            <Icon aria-hidden className="size-3.5" />
          </label>
        );
      })}
    </div>
  );
}
