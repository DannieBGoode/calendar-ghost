/* @vitest-environment happy-dom */
import { focusManager, QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { act } from "react"
import { createRoot, type Root } from "react-dom/client"
import { afterEach, beforeEach, expect, it, vi } from "vitest"

import { OwnEmailItem } from "@/features/settings-own-email"
import { StaticI18nProvider } from "@/i18n/provider"
import { testI18n } from "@/i18n/testing"
import { jsonResponse, settle } from "@/lib/page-testing"

const pending = (id: string, email = `${id}@example.test`) => ({ mode: "verified", reason: null, pending: { id, email, expires_at: "2026-10-22T12:00:00Z" } })
let container: HTMLDivElement
let root: Root
let client: QueryClient
let status = pending("one")
let finishCancel: (value: Response) => void
beforeEach(() => {
  container = document.createElement("div"); document.body.append(container)
  status = pending("one")
  vi.stubGlobal("fetch", vi.fn((input: string | URL, init?: RequestInit) => {
    if (init?.method === "DELETE") return new Promise<Response>((resolve) => { finishCancel = resolve })
    return Promise.resolve(jsonResponse(status))
  }))
})
afterEach(() => {
  act(() => root.unmount()); client.clear(); container.remove(); focusManager.setFocused(undefined); vi.restoreAllMocks()
})
async function render() {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(["session"], { authenticated: true, user: { id: "owner" } })
  root = createRoot(container)
  act(() => root.render(<StaticI18nProvider i18n={testI18n()}><QueryClientProvider client={client}><OwnEmailItem email="current@example.test" /></QueryClientProvider></StaticI18nProvider>))
  await settle()
}
function button(text: string) { return [...container.querySelectorAll("button")].find((b) => b.textContent === text)! }

it("keeps a newer pending request when an older cancellation finishes, without announcing the newer one cancelled", async () => {
  await render()
  act(() => button("Cancel email change").click())
  await settle()
  status = pending("two")
  await act(() => client.setQueryData(["own-email-change", "owner"], status))
  act(() => finishCancel(jsonResponse(null, 204)))
  await settle()
  expect(container.textContent).toContain("two@example.test")
  expect(container.textContent).not.toContain("one@example.test")
  expect(container.querySelector("[role=status]")?.textContent).toBe("")
  expect(vi.mocked(fetch).mock.calls.some(([url, init]) => (typeof url === "string" && url.endsWith("request_id=one")) && init?.method === "DELETE")).toBe(true)
})

it("refetches on window focus and wraps long addresses without truncating them", async () => {
  const long = `${"long".repeat(45)}@example.test`
  status = pending("one", long)
  await render()
  expect(container.textContent).toContain(long)
  expect(container.querySelector('[class*="overflow-wrap:anywhere"]')).not.toBeNull()
  status = pending("two")
  act(() => focusManager.setFocused(false))
  act(() => focusManager.setFocused(true))
  await settle()
  expect(container.textContent).toContain("two@example.test")
  expect(container.textContent).not.toContain(long)
})

it("keeps cancellation available when SMTP is removed and requires clearing the pending request before direct change", async () => {
  status = { ...pending("one"), mode: "direct" }
  await render()
  expect(button("Change email").disabled).toBe(true)
  expect(button("Cancel email change").disabled).toBe(false)
  expect(container.textContent).toContain("Cancel the pending change")
})

it("clears the previous local result as a new cancellation starts", async () => {
  await render()
  const region = container.querySelector("[role=status]")
  act(() => button("Cancel email change").click())
  await settle()
  act(() => finishCancel(jsonResponse(null, 204)))
  await settle()
  expect(region?.textContent).toBe("The pending email change was cancelled.")
  act(() => button("Cancel email change").click())
  await settle()
  expect(container.querySelector("[role=status]")).toBe(region)
  expect(region?.textContent).toBe("")
  act(() => finishCancel(jsonResponse(null, 204)))
  await settle()
})
