import { HealthBadge } from "@/components/health-badge";

export default function Home() {
  return (
    <main className="mx-auto flex min-h-dvh max-w-5xl flex-col gap-8 px-6 py-12">
      <header className="flex items-center justify-between">
        <h1 className="text-2xl font-semibold tracking-tight">Teky</h1>
        <HealthBadge />
      </header>
      <section className="rounded-lg border border-dashed p-10 text-center text-sm text-zinc-500">
        Nothing waiting for review.
      </section>
    </main>
  );
}
