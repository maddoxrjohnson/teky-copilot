import * as React from "react";
import { cn } from "cn";

/** A plain <select>, for lists that need disabled options or a form's own option text. */
function NativeSelect({ className, ...props }: React.ComponentProps<"select">) {
  return (
    <select
      data-slot="native-select"
      className={cn(
        "border-input focus-visible:border-ring focus-visible:ring-ring/50 dark:bg-input/30 h-8 w-full rounded-lg border bg-transparent px-2 text-sm outline-none focus-visible:ring-3",
        className,
      )}
      {...props}
    />
  );
}

export { NativeSelect };
