import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, renderHook, type RenderOptions } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactElement, ReactNode } from "react";

import { Toaster } from "@/components/ui/sonner";

export function makeTestQueryClient() {
  return new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: Infinity, staleTime: Infinity },
      mutations: { retry: false },
    },
  });
}

function wrapperFor(queryClient: QueryClient) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={queryClient}>
        {children}
        <Toaster />
      </QueryClientProvider>
    );
  };
}

type Options = Omit<RenderOptions, "wrapper"> & { queryClient?: QueryClient };

export function renderWithProviders(
  ui: ReactElement,
  { queryClient = makeTestQueryClient(), ...options }: Options = {},
) {
  return {
    user: userEvent.setup(),
    queryClient,
    ...render(ui, { wrapper: wrapperFor(queryClient), ...options }),
  };
}

export function renderHookWithProviders<T>(
  hook: () => T,
  { queryClient = makeTestQueryClient() }: { queryClient?: QueryClient } = {},
) {
  return { queryClient, ...renderHook(hook, { wrapper: wrapperFor(queryClient) }) };
}
