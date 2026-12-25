/* @vitest-environment happy-dom */

import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { act } from "react"
import { createRoot, type Root } from "react-dom/client"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import { PasswordResetPage } from "./password-reset-page"
import { ThemeProvider } from "@/components/theme-provider"
import { StaticI18nProvider } from "@/i18n/provider"
import { pseudoI18n, testI18n, untranslatedText } from "@/i18n/testing"
import type { I18n } from "@/i18n/translator"
import { jsonResponse, NO_CONTENT, openAt, serveApi, settle, typeInto } from "@/lib/page-testing"

const TOKEN = "reset_synthetic-token"

let container: HTMLDivElement
let root: Root | null = null
let address: string

beforeEach(() => {
  container = document.createElement("div")
  document.body.append(container)
  address = window.location.href
})

afterEach(() => {
  if (root) {
    act(() => root?.unmount())
    root = null
  }
  container.remove()
  openAt(address)
  vi.restoreAllMocks()
})

async function renderPage(i18n: I18n, hash = `#${TOKEN}`) {
  openAt(`http://localhost:8000/password-reset${hash}`)
  root = createRoot(container)
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  act(() => {
    root?.render(
      <StaticI18nProvider i18n={i18n}>
        <ThemeProvider>
          <QueryClientProvider client={queryClient}>
            <PasswordResetPage />
          </QueryClientProvider>
        </ThemeProvider>
      </StaticI18nProvider>,
    )
  })
  await settle()
}

async function resetTo(password: string) {
  const [first, second] = container.querySelectorAll<HTMLInputElement>("input[type=password]")
  typeInto(first!, password)
  typeInto(second!, password)
  await act(async () => {
    container.querySelector("form")!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }))
    await new Promise((resolve) => setTimeout(resolve, 0))
  })
  await settle()
}

describe("PasswordResetPage", () => {
  it("translates the form, the refusal, and the confirmation", async () => {
    serveApi({
      "POST /api/v1/password-resets/check": jsonResponse({ usable: true }),
      "POST /api/v1/password-resets": NO_CONTENT,
    })
    await renderPage(pseudoI18n())
    expect(container.querySelector("form")).not.toBeNull()
    expect(untranslatedText(container)).toEqual([])

    await resetTo("a very long password")
    expect(container.querySelector("form")).toBeNull()
    expect(untranslatedText(container)).toEqual([])

    act(() => root?.unmount())
    root = null
    serveApi({ "POST /api/v1/password-resets/check": jsonResponse({ usable: false }) })
    await renderPage(pseudoI18n())
    expect(untranslatedText(container)).toEqual([])
  })

  it.each(["administrator_synthetic", "self_service_synthetic"])("completes %s with neutral copy and offers sign-in", async (token) => {
    const calls = serveApi({
      "POST /api/v1/password-resets/check": jsonResponse({ usable: true }),
      "POST /api/v1/password-resets": NO_CONTENT,
    })
    await renderPage(testI18n(), `#${token}`)
    expect(calls[0]).toEqual({ method: "POST", path: "/api/v1/password-resets/check", query: new URLSearchParams(), body: { token } })

    await resetTo("a very long password")

    expect(calls.find((call) => call.path === "/api/v1/password-resets")).toEqual({
      method: "POST",
      path: "/api/v1/password-resets",
      query: new URLSearchParams(),
      body: { token, password: "a very long password" },
    })
    expect(container.querySelector("h2")?.textContent).toBe("Your password was changed")
    expect(container.textContent).not.toContain("administrator")
    expect(calls.some((call) => call.path === "/api/v1/session")).toBe(false)
    expect(container.querySelector<HTMLAnchorElement>("a[href='/']")?.textContent).toBe("Sign in")
    // The used link leaves the address bar.
    expect(window.location.hash).toBe("")
  })

  it("starts over for a newer link opened in the same tab", async () => {
    serveApi({
      "POST /api/v1/password-resets/check": jsonResponse({ usable: true }),
      "POST /api/v1/password-resets": NO_CONTENT,
    })
    await renderPage(testI18n())
    await resetTo("a very long password")
    expect(container.querySelector("h2")?.textContent).toBe("Your password was changed")

    // Opening another link to this page changes only the fragment; the page is not reloaded.
    const calls = serveApi({
      "POST /api/v1/password-resets/check": jsonResponse({ usable: true }),
      "POST /api/v1/password-resets": NO_CONTENT,
    })
    act(() => {
      window.location.hash = "#reset_newer-token"
    })
    await settle()

    expect(calls[0]).toEqual({ method: "POST", path: "/api/v1/password-resets/check", query: new URLSearchParams(), body: { token: "reset_newer-token" } })
    expect(container.querySelector("h2")?.textContent).toBe("Your new password")
    expect(container.querySelector<HTMLInputElement>("input[type=password]")!.value).toBe("")
    await resetTo("another long password")
    expect(calls.find((call) => call.path === "/api/v1/password-resets")?.body).toEqual({
      token: "reset_newer-token",
      password: "another long password",
    })
  })

  it("ignores an older link's answer that arrives after a newer link was opened", async () => {
    serveApi({ "POST /api/v1/password-resets/check": jsonResponse({ usable: true }) })
    const served = vi.mocked(fetch).getMockImplementation()!
    let answerOlder: (response: Response) => void = () => undefined
    vi.mocked(fetch).mockImplementation((input: string | URL | Request, init?: RequestInit) => {
      const url = input instanceof Request ? input.url : String(input)
      if (url !== "/api/v1/password-resets") return served(input, init)
      return new Promise<Response>((resolve) => {
        answerOlder = resolve
      })
    })
    await renderPage(testI18n())
    await resetTo("a very long password")

    act(() => {
      window.location.hash = "#reset_newer-token"
    })
    await settle()
    act(() => answerOlder(NO_CONTENT))
    await settle()

    // The newer link stays in the address, so it still works after a reload.
    expect(window.location.hash).toBe("#reset_newer-token")
    expect(container.querySelector("h2")?.textContent).toBe("Your new password")
    expect(container.querySelector("form")).not.toBeNull()
  })

  it("offers email recovery from an expired link when configured", async () => {
    serveApi({
      "POST /api/v1/password-resets/check": jsonResponse({ usable: false }),
      "GET /api/v1/setup": jsonResponse({ password_reset_available: true }),
    })
    await renderPage(testI18n())
    expect(container.querySelector("a[href='/forgot-password']")?.textContent).toBe("Request a new link")
    expect(container.querySelector("a[href='/']")).not.toBeNull()
  })

  it("accepts 1,024 characters, rejects 1,025, and never persists the proof or signs in", async () => {
    const calls = serveApi({
      "POST /api/v1/password-resets/check": jsonResponse({ usable: true }),
      "POST /api/v1/password-resets": NO_CONTENT,
    })
    const local = vi.spyOn(Storage.prototype, "setItem")
    await renderPage(testI18n())
    const fields = container.querySelectorAll<HTMLInputElement>("input[type=password]")
    expect(fields[0]?.maxLength).toBe(1024)
    expect(fields[1]?.maxLength).toBe(1024)
    await resetTo("a".repeat(1025))
    expect(calls.some((call) => call.path === "/api/v1/password-resets")).toBe(false)
    await resetTo("a".repeat(1024))
    expect(container.querySelector("h2")?.textContent).toBe("Your password was changed")
    expect(container.textContent).not.toContain("administrator created")
    expect(calls.some((call) => call.path === "/api/v1/session")).toBe(false)
    expect(local.mock.calls.some((call) => call.some((value) => value.includes(TOKEN)))).toBe(false)
    expect(window.location.hash).toBe("")
  })

  it("refuses a link that was used or expired", async () => {
    serveApi({ "POST /api/v1/password-resets/check": jsonResponse({ usable: false }) })
    await renderPage(testI18n())
    expect(container.querySelector("form")).toBeNull()
    expect(container.querySelector("h2")?.textContent).toBe("This link cannot be used")
  })

  it("offers recovery when the proof expires before completion", async () => {
    serveApi({
      "POST /api/v1/password-resets/check": jsonResponse({ usable: true }),
      "POST /api/v1/password-resets": jsonResponse({ detail: "gone", code: "link_unusable", params: {} }, 410),
      "GET /api/v1/setup": jsonResponse({ password_reset_available: true }),
    })
    await renderPage(testI18n())
    await resetTo("a very long password")
    expect(container.querySelector("h2")?.textContent).toBe("This link cannot be used")
    expect(container.querySelector("a[href='/forgot-password']")).not.toBeNull()
  })
})
