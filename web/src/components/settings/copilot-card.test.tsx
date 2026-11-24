import { screen, waitFor, within } from "@testing-library/react";
import { HttpResponse } from "msw";
import { describe, expect, it } from "vitest";

import type { CopilotPairing } from "@/lib/api/types";
import { mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { CopilotCard } from "./copilot-card";

const NOW = "2026-10-20T12:00:00Z";

function pairing(overrides: Partial<CopilotPairing> = {}): CopilotPairing {
  return {
    id: "00000000-0000-4000-8000-00000000aaaa",
    label: "Laptop Chrome",
    created_at: NOW,
    last_used_at: null,
    revoked_at: null,
    extension_version: null,
    ...overrides,
  };
}

describe("CopilotCard", () => {
  it("pairs a browser and shows the connection code once", async () => {
    let pairings: CopilotPairing[] = [];
    let sent: unknown;
    server.use(
      mockApi.get("/api/copilot/pairings", () => pairings),
      mockApi.post(
        "/api/copilot/pairings",
        async ({ request }) => {
          sent = await request.json();
          const created = pairing({ label: "Work laptop" });
          pairings = [created];
          return {
            id: created.id,
            token: "tok-secret-123",
            connection_code: "code-secret-456",
            label: "Work laptop",
            created_at: NOW,
          };
        },
        201,
      ),
    );
    const { user } = renderWithProviders(<CopilotCard />);
    expect(await screen.findByText("No browser is paired yet.")).toBeInTheDocument();

    await user.type(screen.getByLabelText("Label"), "Work laptop");
    await user.click(screen.getByRole("button", { name: "Pair the extension" }));

    const code = await screen.findByLabelText("Connection code");
    expect(code).toHaveValue("code-secret-456");
    expect(code).toHaveAttribute("readonly");
    // The bare token waits under Advanced, for pairing by hand.
    const token = screen.getByLabelText("Pairing token");
    expect(token).not.toBeVisible();
    await user.click(screen.getByText("Advanced"));
    expect(token).toBeVisible();
    expect(token).toHaveValue("tok-secret-123");
    expect(sent).toEqual({ label: "Work laptop" });
    const list = await screen.findByRole("list", { name: "Pairings" });
    expect(list).toHaveTextContent("Work laptop");
    expect(list).toHaveTextContent("never used");
    expect(list).not.toHaveTextContent("tok-secret-123");

    expect(list).not.toHaveTextContent("code-secret-456");

    await user.click(screen.getByRole("button", { name: "Copy connection code" }));
    expect(await navigator.clipboard.readText()).toBe("code-secret-456");
    expect(await screen.findByText("Connection code copied")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Copy pairing token" }));
    expect(await navigator.clipboard.readText()).toBe("tok-secret-123");
    expect(await screen.findByText("Token copied")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Done" }));
    expect(screen.queryByLabelText("Connection code")).not.toBeInTheDocument();
  });

  it("shows how to get the extension, open while nothing is paired", async () => {
    server.use(mockApi.get("/api/copilot/pairings", () => []));
    renderWithProviders(<CopilotCard />);
    await screen.findByText("No browser is paired yet.");

    const details = screen.getByText("How to install the extension").closest("details")!;
    expect(details).toHaveAttribute("open");
    expect(screen.getByRole("link", { name: /Chrome Web Store/ })).toHaveAttribute(
      "href",
      "https://chromewebstore.google.com/detail/teky-copilot/ajhmepdlddpcmblfhkaehlehncpfcgpa",
    );
    expect(screen.getByRole("list", { name: "Install steps" })).toBeVisible();
  });

  it("folds the install steps away once a browser is paired", async () => {
    server.use(mockApi.get("/api/copilot/pairings", () => [pairing()]));
    renderWithProviders(<CopilotCard />);
    await screen.findByRole("list", { name: "Pairings" });

    const details = screen.getByText("How to install the extension").closest("details")!;
    expect(details).not.toHaveAttribute("open");
    expect(screen.getByRole("list", { name: "Install steps" })).not.toBeVisible();
  });

  it("says to add it from the store, remove a downloaded copy, and that Chrome updates it", async () => {
    server.use(mockApi.get("/api/copilot/pairings", () => []));
    renderWithProviders(<CopilotCard />);
    await screen.findByText("No browser is paired yet.");

    const steps = screen.getByRole("list", { name: "Install steps" });
    expect(steps).toHaveTextContent("Add to Chrome");
    expect(steps).toHaveTextContent("Remove");
    expect(steps).not.toHaveTextContent("Load unpacked");
    expect(screen.getByText(/updates it on its own/)).toBeInTheDocument();
  });

  it("shows each browser's extension version and says when one is behind", async () => {
    server.use(
      mockApi.get("/api/copilot/extension", () => ({
        latest_version: "0.10.0",
        download_url: "http://localhost:3000/teky-copilot.zip",
      })),
      mockApi.get("/api/copilot/pairings", () => [
        pairing({ id: "new", label: "Current", extension_version: "0.10.0", last_used_at: NOW }),
        pairing({ id: "behind", label: "Behind", extension_version: "0.9.1", last_used_at: NOW }),
        pairing({ id: "old", label: "Old build", last_used_at: NOW }),
        pairing({ id: "unused", label: "Unused" }),
      ]),
    );
    renderWithProviders(<CopilotCard />);
    const list = await screen.findByRole("list", { name: "Pairings" });
    const row = (name: string) => within(list).getByText(name).closest("li")!;

    expect(row("Current")).toHaveTextContent("version 0.10.0");
    expect(await within(row("Behind")).findByText(/A new version is available/)).toHaveTextContent(
      "A new version is available (0.10.0; this browser has 0.9.1).",
    );
    const update = within(row("Behind")).getByRole("list", { name: "Update steps" });
    expect(update).toHaveTextContent("Web Store");
    expect(update).toHaveTextContent("Update");
    expect(within(row("Behind")).queryByRole("link", { name: /Download/ })).not.toBeInTheDocument();
    // A build from before extensions reported a version had no fixed ID, so it pairs again.
    const old = row("Old build");
    expect(within(old).getByText(/A new version is available/)).toBeInTheDocument();
    expect(old).toHaveTextContent("asks for a connection code once");
    expect(old).toHaveTextContent("then revoke this one");
    expect(row("Behind")).not.toHaveTextContent("connection code");
    expect(within(row("Current")).queryByText(/A new version/)).not.toBeInTheDocument();
    expect(within(row("Unused")).queryByText(/A new version/)).not.toBeInTheDocument();
  });

  it("revokes a pairing", async () => {
    let pairings = [pairing(), pairing({ id: "old", label: "Old desktop", revoked_at: NOW })];
    let revoked: unknown;
    server.use(
      mockApi.get("/api/copilot/pairings", () => pairings),
      mockApi.delete("/api/copilot/pairings/{pairing_id}", ({ params }) => {
        revoked = params.pairing_id;
        pairings = pairings.map((p) => (p.id === revoked ? { ...p, revoked_at: NOW } : p));
        return new HttpResponse(null, { status: 204 });
      }),
    );
    const { user } = renderWithProviders(<CopilotCard />);

    const list = await screen.findByRole("list", { name: "Pairings" });
    const old = within(list).getByText("Old desktop").closest("li")!;
    expect(within(old).getByText("Revoked")).toBeInTheDocument();
    expect(within(old).queryByRole("button")).not.toBeInTheDocument();

    await user.click(within(list).getByRole("button", { name: "Revoke Laptop Chrome" }));

    await waitFor(() => expect(within(list).getAllByText("Revoked")).toHaveLength(2));
    expect(revoked).toBe(pairing().id);
    expect(await screen.findByText("Pairing revoked")).toBeInTheDocument();
  });
});
