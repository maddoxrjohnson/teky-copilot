import { Button } from "@/components/ui/button";

export function ErrorState({
  title,
  error,
  description = error.message,
  onRetry,
}: {
  title: string;
  error: Error;
  description?: string;
  onRetry?: () => void;
}) {
  return (
    <div role="alert" className="rounded-lg border p-6 text-sm">
      <p className="font-medium">{title}</p>
      <p className="text-muted-foreground mt-1">{description}</p>
      {onRetry && (
        <Button variant="outline" size="sm" className="mt-4" onClick={() => onRetry()}>
          Try again
        </Button>
      )}
    </div>
  );
}
