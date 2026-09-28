// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

const post = vi.fn();
vi.mock("../api/client", () => ({
  api: { post: (...args: unknown[]) => post(...args) },
  errorDetail: (_e: unknown, fallback: string) => fallback,
}));

import ConsoleLoginPage from "./ConsoleLoginPage";
import { useAuthStore } from "../store/authStore";

const fill = () => {
  fireEvent.change(screen.getByLabelText("Operator"), { target: { value: "root" } });
  fireEvent.change(screen.getByLabelText("Passphrase"), { target: { value: "correct-horse-battery" } });
  fireEvent.click(screen.getByRole("button", { name: /authenticate/i }));
};

afterEach(() => {
  cleanup();
  post.mockReset();
  useAuthStore.setState({ token: null, kind: null, me: null });
});

describe("the operator console sign-in", () => {
  it("asks for the operator's details and signs them in as the operator", async () => {
    post.mockResolvedValue({ data: { access_token: "operator-token" } });
    render(<MemoryRouter><ConsoleLoginPage /></MemoryRouter>);
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Restricted access");

    fill();
    await waitFor(() => expect(post).toHaveBeenCalledWith("/auth/login", { email: "root", password: "correct-horse-battery", console: true }));
    await waitFor(() => expect(useAuthStore.getState().kind).toBe("operator"));
  });

  it("sends a customer to their own log in page instead of failing silently", async () => {
    post.mockRejectedValue({ response: { status: 403, headers: { "x-auth-reason": "wrong-door" }, data: { detail: "..." } } });
    render(<MemoryRouter><ConsoleLoginPage /></MemoryRouter>);
    fill();
    expect((await screen.findByRole("alert")).textContent).toContain("/login");
    expect(useAuthStore.getState().token).toBeNull();
  });

  it("says nothing useful about a wrong passphrase", async () => {
    post.mockRejectedValue({ response: { status: 401, headers: {}, data: { detail: "Invalid credentials" } } });
    render(<MemoryRouter><ConsoleLoginPage /></MemoryRouter>);
    fill();
    expect((await screen.findByRole("alert")).textContent).toBe("Those details do not match.");
  });
});
