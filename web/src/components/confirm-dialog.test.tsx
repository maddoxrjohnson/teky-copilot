import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";

import { ConfirmDialog } from "./confirm-dialog";

function Harness({ onConfirm = () => {}, ...props }: Partial<Parameters<typeof ConfirmDialog>[0]>) {
  const [open, setOpen] = useState(true);
  return (
    <ConfirmDialog
      open={open}
      onOpenChange={setOpen}
      title="Delete the thing?"
      description="It can't come back."
      confirmLabel="Delete"
      onConfirm={onConfirm}
      {...props}
    />
  );
}

describe("ConfirmDialog", () => {
  it("closes and runs the action on confirm", async () => {
    const onConfirm = vi.fn();
    const user = userEvent.setup();
    render(<Harness onConfirm={onConfirm} />);

    const dialog = screen.getByRole("dialog", { name: "Delete the thing?" });
    expect(dialog).toHaveAccessibleDescription("It can't come back.");
    await user.click(screen.getByRole("button", { name: "Delete" }));

    expect(onConfirm).toHaveBeenCalledOnce();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("closes without running the action on cancel", async () => {
    const onConfirm = vi.fn();
    const user = userEvent.setup();
    render(<Harness onConfirm={onConfirm} cancelLabel="Keep it" />);

    await user.click(screen.getByRole("button", { name: "Keep it" }));

    expect(onConfirm).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("can't be confirmed again while the action is running", () => {
    render(<Harness pending />);
    expect(screen.getByRole("button", { name: "Delete" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeEnabled();
  });

  it("keeps confirm off while disabled", () => {
    render(<Harness disabled />);
    expect(screen.getByRole("button", { name: "Delete" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeEnabled();
  });

  it("starts on the confirm button, or on Cancel when asked", () => {
    const { unmount } = render(<Harness />);
    expect(screen.getByRole("button", { name: "Delete" })).toHaveFocus();
    unmount();

    render(<Harness focusCancel />);
    expect(screen.getByRole("button", { name: "Cancel" })).toHaveFocus();
  });

  it("shows extra choices between the description and the buttons", () => {
    render(
      <Harness>
        <label>
          <input type="checkbox" /> Also the backups
        </label>
      </Harness>,
    );
    expect(screen.getByRole("checkbox", { name: "Also the backups" })).toBeInTheDocument();
  });
});
