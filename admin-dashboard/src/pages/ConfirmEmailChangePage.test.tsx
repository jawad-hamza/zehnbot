// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { api } from "../api/client";
import { useAuthStore } from "../store/authStore";
import { ConfirmEmailChangePage } from "./AuthLandingPages";

let root: Root, host: HTMLDivElement;

beforeEach(() => {
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  host = document.body.appendChild(document.createElement("div"));
  root = createRoot(host);
});
afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.restoreAllMocks();
});

async function open(url: string) {
  await act(async () => {
    root.render(<MemoryRouter initialEntries={[url]}><ConfirmEmailChangePage /></MemoryRouter>);
  });
}

it("makes the change, names the new address, and signs nobody in", async () => {
  const before = useAuthStore.getState().token;
  const post = vi.spyOn(api, "post").mockResolvedValue({ data: { success: true, email: "new@acme.com" } });
  await open("/confirm-email?token=abc.def");
  expect(post).toHaveBeenCalledTimes(1);
  expect(post).toHaveBeenCalledWith("/auth/confirm-email-change", { token: "abc.def" });
  expect(host.textContent).toContain("log in with new@acme.com");
  expect(useAuthStore.getState().token).toBe(before);
});

it("says so when the link is old or incomplete", async () => {
  const post = vi.spyOn(api, "post").mockRejectedValue({ response: { data: { detail: "This link is not valid any more." } } });
  await open("/confirm-email?token=old-token");
  expect(host.textContent).toContain("This link is not valid any more.");
  expect(post).toHaveBeenCalledTimes(1);
});
