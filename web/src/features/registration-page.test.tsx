/* @vitest-environment happy-dom */

import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { act } from "react"
import { createRoot, type Root } from "react-dom/client"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import { RegistrationPage } from "./registration-page"
import { ThemeProvider } from "@/components/theme-provider"
import { StaticI18nProvider } from "@/i18n/provider"
import { pseudoI18n, testI18n, untranslatedText } from "@/i18n/testing"
import type { I18n } from "@/i18n/translator"
import { jsonResponse, openAt, serveApi, settle, typeInto } from "@/lib/page-testing"

const TOKEN = "inv_synthetic-token"
const SIGNED_IN = {
  authenticated: true,
  installation_sends_email: false,
  user: { id: "u2", email: "robin@example.test", role: "user", notify_by_email: true, instant_sync: true, instant_sync_availability: "on", instant_sync_help: null, language: null },
}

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

async function renderPage(i18n: I18n, hash: string, onSignedIn = vi.fn()) {
  openAt(`http://localhost:8000/verify-email${hash}`)
  root = createRoot(container)
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  act(() => {
    root?.render(
      <StaticI18nProvider i18n={i18n}>
        <ThemeProvider>
          <QueryClientProvider client={queryClient}>
            <RegistrationPage onSignedIn={onSignedIn} />
          </QueryClientProvider>
        </ThemeProvider>
      </StaticI18nProvider>,
    )
  })
  await settle()
  return onSignedIn
}

async function submit() {
  await act(async () => {
    container.querySelector("form")!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }))
    await new Promise((resolve) => setTimeout(resolve, 0))
  })
  await settle()
}

describe("RegistrationPage", () => {
  it("keeps sign-in available on a usable verification form and temporary completion failure", async () => {
    serveApi({ "POST /api/v1/registrations/check": jsonResponse({ usable: true, email: "robin@example.test" }), "POST /api/v1/registrations": jsonResponse({ code: "registration_unavailable" }, 503) })
    await renderPage(testI18n(), `#${TOKEN}`)
    expect(container.querySelector("a[href='/']")).not.toBeNull()
    const fields = container.querySelectorAll<HTMLInputElement>("input[type=password]")
    typeInto(fields[0]!, "a very long password")
    typeInto(fields[1]!, "a very long password")
    await submit()
    expect(container.querySelector("form")).not.toBeNull()
    expect(container.querySelector("[role=alert]")?.textContent).toContain("Joining is unavailable")
    expect(container.querySelector("a[href='/']")).not.toBeNull()
  })

  it("translates the bound-email form and bounds passwords", async () => {
    serveApi({ "POST /api/v1/registrations/check": jsonResponse({ usable: true, email: "long-email-address-with-several-parts@example.test" }) })
    await renderPage(pseudoI18n(), `#${TOKEN}`)
    expect(untranslatedText(container, ["long-email-address-with-several-parts@example.test"])).toEqual([])
    expect([...container.querySelectorAll<HTMLInputElement>("input[type=password]")].every((input) => input.maxLength === 1024)).toBe(true)
  })
  it.each([429, 503])("retains a live proof after a temporary check refusal: %s", async (status) => {
    serveApi({ "POST /api/v1/registrations/check": jsonResponse({ code: "registration_unavailable" }, status) })
    await renderPage(testI18n(), `#${TOKEN}`)
    expect(container.querySelector("form")).toBeNull()
    expect(container.querySelector("[role=alert]")).not.toBeNull()
    expect([...container.querySelectorAll("button")].some((button) => button.textContent === "Check link again")).toBe(true)
    expect(window.location.hash).toBe(`#${TOKEN}`)
  })
  it("ignores an older completion after a new fragment opens", async () => {
    serveApi({ "POST /api/v1/registrations/check": jsonResponse({ usable: true, email: "robin@example.test" }) })
    const normal = vi.mocked(fetch).getMockImplementation()!
    let answer: (response: Response) => void = () => undefined
    vi.mocked(fetch).mockImplementation((input: string | URL | Request, init?: RequestInit) => {
      if ((input instanceof Request ? input.url : String(input)) === "/api/v1/registrations") return new Promise<Response>((resolve) => { answer = resolve })
      return normal(input, init)
    })
    const done = await renderPage(testI18n(), `#${TOKEN}`)
    const fields = container.querySelectorAll<HTMLInputElement>("input[type=password]")
    typeInto(fields[0]!, "a very long password")
    typeInto(fields[1]!, "a very long password")
    await submit()
    act(() => { window.location.hash = "#newer-proof" })
    await settle()
    act(() => answer(jsonResponse(SIGNED_IN)))
    await settle()
    expect(done).not.toHaveBeenCalled()
    expect(window.location.hash).toBe("#newer-proof")
    expect(container.querySelector<HTMLInputElement>("input[type=password]")!.value).toBe("")
  })

  it("shows_bound_email_and_confirms_password", async () => {
    const calls = serveApi({ "POST /api/v1/registrations/check": jsonResponse({ usable: true, email: "robin@example.test" }), "POST /api/v1/registrations": jsonResponse(SIGNED_IN) })
    const done = await renderPage(testI18n(), `#${TOKEN}`)
    expect(container.textContent).toContain("robin@example.test")
    expect(container.querySelector("input[type=email]")).toBeNull()
    const fields = container.querySelectorAll<HTMLInputElement>("input[type=password]")
    typeInto(fields[0]!, "a very long password")
    typeInto(fields[1]!, "different password")
    expect(container.querySelector<HTMLButtonElement>("button[type=submit]")!.disabled).toBe(true)
    typeInto(fields[1]!, "a very long password")
    await submit()
    expect(calls.find((call) => call.path === "/api/v1/registrations/check")).toMatchObject({ query: new URLSearchParams(), body: { token: TOKEN } })
    expect(calls.find((call) => call.path === "/api/v1/registrations")).toMatchObject({ query: new URLSearchParams(), body: { token: TOKEN, password: "a very long password" } })
    expect(done).toHaveBeenCalledOnce()
    expect(window.location.hash).toBe("")
  })
  it("new_fragment_cannot_submit_old_proof", async () => {
    const calls = serveApi({ "POST /api/v1/registrations/check": jsonResponse({ usable: true, email: "robin@example.test" }) })
    await renderPage(testI18n(), `#${TOKEN}`)
    const fields = container.querySelectorAll<HTMLInputElement>("input[type=password]")
    typeInto(fields[0]!, "a very long password")
    typeInto(fields[1]!, "a very long password")
    openAt("http://localhost:8000/verify-email#newer-proof")
    await submit()
    expect(calls.some((call) => call.path === "/api/v1/registrations")).toBe(false)
  })
  it.each([false, true])("unusable_and_raced_proofs_offer_safe_recovery: %s", async (race) => {
    serveApi({ "GET /api/v1/setup": jsonResponse({ administrator_configured: true, public_registration_available: true, password_reset_available: true }), "POST /api/v1/registrations/check": jsonResponse({ usable: race, email: race ? "robin@example.test" : null }), "POST /api/v1/registrations": jsonResponse({ code: "link_unusable" }, 410) })
    await renderPage(testI18n(), `#${TOKEN}`)
    if (race) {
      const fields = container.querySelectorAll<HTMLInputElement>("input[type=password]")
      typeInto(fields[0]!, "a very long password")
      typeInto(fields[1]!, "a very long password")
      await submit()
    }
    expect(container.querySelector("form")).toBeNull()
    expect(container.querySelector("a[href='/sign-up']")).not.toBeNull()
    expect(container.querySelector("a[href='/']")).not.toBeNull()
  })
  it("session_failure_offers_sign_in", async () => {
    const calls = serveApi({ "POST /api/v1/registrations/check": jsonResponse({ usable: true, email: "robin@example.test" }), "POST /api/v1/registrations": jsonResponse({ code: "incorrect_credentials" }, 401) })
    await renderPage(testI18n(), `#${TOKEN}`)
    const fields = container.querySelectorAll<HTMLInputElement>("input[type=password]")
    typeInto(fields[0]!, "a very long password")
    typeInto(fields[1]!, "a very long password")
    await submit()
    expect(container.querySelector("form")).toBeNull()
    expect(container.textContent).toContain("Your account was created")
    expect(container.querySelector("a[href='/']")).not.toBeNull()
    expect(calls.filter((call) => call.path === "/api/v1/registrations")).toHaveLength(1)
  })
})

it.each(["%E0%A4%A", "x".repeat(129), "%C3%A9"])("offers unusable recovery for a rejected token: %s", async (token) => {
  serveApi({ "POST /api/v1/registrations/check": jsonResponse({ code: "invalid_request", detail: "Request validation failed" }, 422), "GET /api/v1/setup": jsonResponse({ administrator_configured: true, public_registration_available: true }) })
  await renderPage(testI18n(), `#${token}`)
  expect(container.textContent).toContain("This verification link cannot be used")
  expect([...container.querySelectorAll("button")].some((button) => button.textContent === "Check link again")).toBe(false)
})
