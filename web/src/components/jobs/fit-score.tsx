import { cn } from "@/lib/utils";

export function FitScore({ score, className }: { score: number | null; className?: string }) {
  if (score === null) {
    return <span className="text-muted-foreground text-xs">Unscored</span>;
  }
  const percent = Math.round(Math.min(1, Math.max(0, score)) * 100);

  return (
    <div className={cn("flex items-center gap-2", className)}>
      <div aria-hidden className="bg-muted h-1.5 w-16 overflow-hidden rounded-full">
        <div
          className={cn(
            "h-full rounded-full",
            percent >= 75 ? "bg-emerald-500" : percent >= 50 ? "bg-amber-500" : "bg-rose-500",
          )}
          style={{ width: `${percent}%` }}
        />
      </div>
      <span className="text-xs tabular-nums">
        {percent}
        <span className="sr-only">% fit</span>
      </span>
    </div>
  );
}
