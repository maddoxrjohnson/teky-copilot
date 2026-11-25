import { act, screen, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { queryKeys } from "@/lib/queries/keys";
import { apiError, mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { SchoolNamesCard } from "./school-names-card";

function serve(names: string[] = [], school: string | null = "Northfield State University") {
  const puts: { school: string; other_names: string[] }[] = [];
  server.use(
    mockApi.get("/api/profile/school-names", () => ({ school, other_names: names })),
    mockApi.put("/api/profile/school-names", async ({ request }) => {
      const body = (await request.json()) as { school: string; other_names: string[] };
      puts.push(body);
      return { school, other_names: body.other_names };
    }),
  );
  return puts;
}

describe("SchoolNamesCard", () => {
  it("saves the names he adds", async () => {
    const puts = serve(["NSU"]);
    const { user } = renderWithProviders(<SchoolNamesCard />);

    expect(await screen.findByText("Northfield State University")).toBeVisible();
    expect(screen.getByRole("textbox", { name: "Other name 1" })).toHaveValue("NSU");

    await user.click(screen.getByRole("button", { name: "Add a name" }));
    await user.type(screen.getByRole("textbox", { name: "Other name 2" }), " Northfield State ");
    await user.click(screen.getByRole("button", { name: "Add a name" }));
    await user.click(screen.getByRole("button", { name: "Remove other name 3" }));
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(await screen.findByText("Saved")).toBeVisible();
    expect(puts).toEqual([
      { school: "Northfield State University", other_names: ["NSU", "Northfield State"] },
    ]);
  });

  it("clears the names when the resume's school changes", async () => {
    serve(["NSU"]);
    const { queryClient } = renderWithProviders(<SchoolNamesCard />);
    expect(await screen.findByRole("textbox", { name: "Other name 1" })).toHaveValue("NSU");

    serve([], "Lakemont Institute of Technology");
    await act(() => queryClient.invalidateQueries({ queryKey: queryKeys.schoolNames }));

    expect(await screen.findByText("Lakemont Institute of Technology")).toBeVisible();
    expect(screen.queryByRole("textbox", { name: "Other name 1" })).toBeNull();
  });

  it("shows nothing before onboarding", async () => {
    server.use(
      mockApi.get("/api/profile/school-names", () =>
        apiError(404, "profile_missing", "no profile"),
      ),
    );
    const { container } = renderWithProviders(<SchoolNamesCard />);

    await waitFor(() => expect(container.querySelector("[data-slot=skeleton]")).toBeNull());
    expect(container.querySelector("form, h2")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("keeps Save off with no school", async () => {
    serve([], null);
    renderWithProviders(<SchoolNamesCard />);

    expect(await screen.findByText(/add your school to your resume first/i)).toBeVisible();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });
});
