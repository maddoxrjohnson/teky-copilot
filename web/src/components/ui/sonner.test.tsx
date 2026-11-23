import { act, render } from "@testing-library/react";
import { toast } from "sonner";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { Toaster } from "./sonner";

describe("Toaster", () => {
  beforeEach(() => {
    localStorage.clear();
    vi.spyOn(window, "matchMedia").mockReturnValue({
      matches: true,
      addEventListener: () => {},
      removeEventListener: () => {},
    } as unknown as MediaQueryList);
  });
  afterEach(() => vi.restoreAllMocks());

  // Sonner hard-codes text colours per theme, so it must match the chosen one, not the OS.
  it("draws toasts in the chosen theme", async () => {
    localStorage.setItem("teky-theme", "light");
    const { container } = render(<Toaster />);
    act(() => void toast.error("Failed", { description: "details" }));
    await vi.waitFor(() =>
      expect(container.ownerDocument.querySelector("[data-sonner-theme]")).not.toBeNull(),
    );
    expect(
      container.ownerDocument
        .querySelector("[data-sonner-theme]")
        ?.getAttribute("data-sonner-theme"),
    ).toBe("light");
  });
});
