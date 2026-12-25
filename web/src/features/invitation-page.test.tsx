/* @vitest-environment happy-dom */

import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { act } from "react"
import { createRoot, type Root } from "react-dom/client"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import { InvitationPage } from "./invitation-page"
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
  openAt(`http://localhost:8000/invitation${hash}`)
  root = createRoot(container)
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  act(() => {
    root?.render(
      <StaticI18nProvider i18n={i18n}>
        <ThemeProvider>
          <QueryClientProvider client={queryClient}>
            <InvitationPage onSignedIn={onSignedIn} />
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

function fillForm(email: string, password: string, confirmation = password) {
  typeInto(container.querySelector<HTMLInputElement>("input[type=email]")!, email)
  const [first, second] = container.querySelectorAll<HTMLInputElement>("input[type=password]")
  typeInto(first!, password)
  typeInto(second!, confirmation)
}

describe("InvitationPage", () => {
  it.each(["direct", "verified"])("offers sign-in from a usable %s Invitation", async (acceptance) => {
    serveApi({ "POST /api/v1/invitations/check": jsonResponse({ usable: true, acceptance }) })
    await renderPage(testI18n(), `#${TOKEN}`)
    expect(container.querySelector("a[href='/']")).not.toBeNull()
  })

  it("states the unusable Invitation recovery instruction once", async () => {
    serveApi({ "POST /api/v1/invitations/check": jsonResponse({ usable: false }) })
    await renderPage(testI18n(), `#${TOKEN}`)
    const text = container.textContent
    expect(text.match(/Ask the person who invited you/g)).toHaveLength(1)
  })

  it("requests verified email under Open without accepting the invitation", async () => {
    const calls = serveApi({ "POST /api/v1/invitations/check": jsonResponse({ usable: true, acceptance: "verified" }), "POST /api/v1/registrations/request": jsonResponse({ accepted: true }, 202) })
    await renderPage(testI18n(), `#${TOKEN}`)
    expect(container.querySelector("input[type=password]")).toBeNull()
    typeInto(container.querySelector<HTMLInputElement>("input[type=email]")!, "robin@example.test")
    await submit()
    expect(calls.find((call) => call.path === "/api/v1/registrations/request")?.body).toEqual({ email: "robin@example.test", invitation_token: TOKEN })
    expect(calls.some((call) => call.path === "/api/v1/invitations/accept")).toBe(false)
    expect(container.textContent).toContain("If this address can join")
    expect(container.querySelector("a[href='/']")).not.toBeNull()
    expect(window.location.hash).toBe(`#${TOKEN}`)
  })

  it("rechecks a direct submission that now needs verification and retains email", async () => {
    serveApi({ "POST /api/v1/invitations/check": jsonResponse({ usable: true, acceptance: "direct" }) })
    await renderPage(testI18n(), `#${TOKEN}`)
    fillForm("robin@example.test", "a very long password")
    const calls = serveApi({ "POST /api/v1/invitations/check": jsonResponse({ usable: true, acceptance: "verified" }), "POST /api/v1/invitations/accept": jsonResponse({ code: "invitation_verification_required" }, 409) })
    await submit()
    expect(calls.some((call) => call.path === "/api/v1/invitations/check")).toBe(true)
    expect(container.querySelector("input[type=password]")).toBeNull()
    expect(container.querySelector<HTMLInputElement>("input[type=email]")!.value).toBe("robin@example.test")
  })

  it.each(["direct", "verified"])("rechecks old Open form after 503 and preserves %s mode without expiring it", async (mode) => {
    serveApi({ "POST /api/v1/invitations/check": jsonResponse({ usable: true, acceptance: "verified" }) })
    await renderPage(testI18n(), `#${TOKEN}`)
    typeInto(container.querySelector<HTMLInputElement>("input[type=email]")!, "robin@example.test")
    serveApi({ "POST /api/v1/invitations/check": jsonResponse({ usable: true, acceptance: mode }), "POST /api/v1/registrations/request": jsonResponse({ code: "registration_unavailable" }, 503) })
    await submit()
    expect(container.querySelector("input[type=password]") !== null).toBe(mode === "direct")
    expect(container.querySelector<HTMLInputElement>("input[type=email]")!.value).toBe("robin@example.test")
    expect(container.textContent).not.toContain("This invitation cannot be used")
    if (mode === "verified") expect(container.querySelector('[role="alert"]')?.textContent).toContain("Joining is unavailable")
    expect(container.querySelector("a[href='/']")).not.toBeNull()
  })

  it("does not submit a direct form after the fragment changes before hashchange", async () => {
    const calls = serveApi({ "POST /api/v1/invitations/check": jsonResponse({ usable: true, acceptance: "direct" }) })
    await renderPage(testI18n(), `#${TOKEN}`)
    fillForm("robin@example.test", "a very long password")
    openAt("http://localhost:8000/invitation#newer-proof")
    await submit()
    expect(calls.some((call) => call.path === "/api/v1/invitations/accept")).toBe(false)
  })

  it("translates the form", async () => {
    serveApi({ "POST /api/v1/invitations/check": jsonResponse({ usable: true }) })
    await renderPage(pseudoI18n(), `#${TOKEN}`)
    expect(container.querySelector("form")).not.toBeNull()
    expect(untranslatedText(container)).toEqual([])
  })

  it("translates the refusal", async () => {
    serveApi({ "POST /api/v1/invitations/check": jsonResponse({ usable: false }) })
    await renderPage(pseudoI18n(), `#${TOKEN}`)
    expect(container.querySelector("form")).toBeNull()
    expect(untranslatedText(container)).toEqual([])
  })

  it("checks the token from the address before offering the form", async () => {
    const calls = serveApi({ "POST /api/v1/invitations/check": jsonResponse({ usable: true }) })
    await renderPage(testI18n(), `#${TOKEN}`)
    expect(calls.find(call => call.path === "/api/v1/invitations/check")).toEqual({ method: "POST", path: "/api/v1/invitations/check", query: new URLSearchParams(), body: { token: TOKEN } })
    expect(container.querySelector("form")).not.toBeNull()
  })

  it("refuses a link that was used, revoked, or expired, and offers to sign in", async () => {
    serveApi({ "POST /api/v1/invitations/check": jsonResponse({ usable: false }) })
    await renderPage(testI18n(), `#${TOKEN}`)
    expect(container.querySelector("form")).toBeNull()
    expect(container.querySelector("h2")?.textContent).toBe("This invitation cannot be used")
    expect(container.querySelector<HTMLAnchorElement>("a[href='/']")?.textContent).toBe("Go to sign in")
  })

  it("refuses an address without a token without asking the server", async () => {
    const calls = serveApi({})
    await renderPage(testI18n(), "")
    expect(calls.some((call) => call.path === "/api/v1/invitations/check")).toBe(false)
    expect(container.querySelector("h2")?.textContent).toBe("This invitation cannot be used")
  })

  it("joins with the token, the email, and a confirmed password, then leaves the token behind", async () => {
    const calls = serveApi({
      "POST /api/v1/invitations/check": jsonResponse({ usable: true }),
      "POST /api/v1/invitations/accept": jsonResponse(SIGNED_IN),
    })
    const onSignedIn = await renderPage(testI18n(), `#${TOKEN}`)
    fillForm("robin@example.test", "a very long password", "a different password")
    expect(container.querySelector<HTMLButtonElement>("button[type=submit]")!.disabled).toBe(true)

    fillForm("robin@example.test", "a very long password")
    await submit()

    expect(calls.find((call) => call.path === "/api/v1/invitations/accept")).toEqual({
      method: "POST",
      path: "/api/v1/invitations/accept",
      query: new URLSearchParams(),
      body: { token: TOKEN, email: "robin@example.test", password: "a very long password" },
    })
    expect(onSignedIn).toHaveBeenCalledOnce()
    expect(window.location.pathname).toBe("/overview")
    expect(window.location.hash).toBe("")
  })

  it("starts over for a newer link opened in the same tab", async () => {
    serveApi({
      "POST /api/v1/invitations/check": jsonResponse({ usable: true }),
      "POST /api/v1/invitations/accept": jsonResponse({ detail: "gone", code: "link_unusable", params: {} }, 410),
    })
    const onSignedIn = await renderPage(testI18n(), `#${TOKEN}`)
    fillForm("robin@example.test", "a very long password")
    await submit()
    expect(container.querySelector('[role="alert"]')).not.toBeNull()

    // Opening another link to this page changes only the fragment; the page is not reloaded.
    const calls = serveApi({
      "POST /api/v1/invitations/check": jsonResponse({ usable: true }),
      "POST /api/v1/invitations/accept": jsonResponse(SIGNED_IN),
    })
    act(() => {
      window.location.hash = "#inv_newer-token"
    })
    await settle()

    expect(calls.find(call => call.path === "/api/v1/invitations/check")).toEqual({ method: "POST", path: "/api/v1/invitations/check", query: new URLSearchParams(), body: { token: "inv_newer-token" } })
    expect(container.querySelector('[role="alert"]')).toBeNull()
    expect(container.querySelector<HTMLInputElement>("input[type=email]")!.value).toBe("")
    fillForm("robin@example.test", "a very long password")
    await submit()
    expect(calls.find((call) => call.path === "/api/v1/invitations/accept")?.body).toEqual({
      token: "inv_newer-token",
      email: "robin@example.test",
      password: "a very long password",
    })
    expect(onSignedIn).toHaveBeenCalledOnce()
  })

  it("ignores an older link's answer that arrives after a newer link was opened", async () => {
    serveApi({ "POST /api/v1/invitations/check": jsonResponse({ usable: true }) })
    const served = vi.mocked(fetch).getMockImplementation()!
    let answerOlder: (response: Response) => void = () => undefined
    vi.mocked(fetch).mockImplementation((input: string | URL | Request, init?: RequestInit) => {
      const url = input instanceof Request ? input.url : String(input)
      if (url !== "/api/v1/invitations/accept") return served(input, init)
      return new Promise<Response>((resolve) => {
        answerOlder = resolve
      })
    })
    const onSignedIn = await renderPage(testI18n(), `#${TOKEN}`)
    fillForm("robin@example.test", "a very long password")
    await submit()

    act(() => {
      window.location.hash = "#inv_newer-token"
    })
    await settle()
    act(() => answerOlder(jsonResponse(SIGNED_IN)))
    await settle()

    expect(onSignedIn).not.toHaveBeenCalled()
    expect(window.location.pathname).toBe("/invitation")
    expect(window.location.hash).toBe("#inv_newer-token")
    expect(container.querySelector("form")).not.toBeNull()
  })

  it("explains a link that stopped working while the form was open", async () => {
    serveApi({
      "POST /api/v1/invitations/check": jsonResponse({ usable: true }),
      "POST /api/v1/invitations/accept": jsonResponse({ detail: "gone", code: "link_unusable", params: {} }, 410),
    })
    const onSignedIn = await renderPage(testI18n(), `#${TOKEN}`)
    fillForm("robin@example.test", "a very long password")
    await submit()

    expect(container.querySelector('[role="alert"]')?.textContent).toBe(
      "This link was already used, replaced, or has expired. Ask your administrator for a new one.",
    )
    expect(onSignedIn).not.toHaveBeenCalled()
  })
})

it.each(["%E0%A4%A", "x".repeat(129), "%C3%A9"])("offers unusable recovery for a rejected token: %s", async (token) => {
  serveApi({ "POST /api/v1/invitations/check": jsonResponse({ code: "invalid_request", detail: "Request validation failed" }, 422), "GET /api/v1/setup": jsonResponse({ administrator_configured: true, public_registration_available: true }) })
  await renderPage(testI18n(), `#${token}`)
  expect(container.textContent).toContain("This invitation cannot be used")
  expect([...container.querySelectorAll("button")].some((button) => button.textContent === "Check link again")).toBe(false)
})
