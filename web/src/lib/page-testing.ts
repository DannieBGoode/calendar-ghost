import { act } from "react"
import { vi } from "vitest"

/** What the API answers: `body` as JSON, refused from status 400 on. */
export function jsonResponse(body: unknown, status = 200): Response {
  return { ok: status < 400, status, json: () => Promise.resolve(body) } as Response
}

export const NO_CONTENT = jsonResponse(null, 204)

/** One request the page made. */
export type Call = { method: string; path: string; query: URLSearchParams; body: unknown }

/** An answer, one a test holds back as a promise, or one chosen at each request. */
export type Answer = Response | Promise<Response> | ((call: Call) => Response | Promise<Response>)

/**
 * Answers the page's requests by "METHOD /path", and any other with `otherwise`. Reads `answers` at
 * each request, so a test can change one. Returns the requests, in order, as the page makes them.
 */
export function serveApi(answers: Record<string, Answer>, otherwise = jsonResponse({})): Call[] {
  const calls: Call[] = []
  vi.stubGlobal(
    "fetch",
    vi.fn((input: string | URL, init?: RequestInit) => {
      const [path = "", search = ""] = String(input).split("?")
      const body: unknown = init?.body ? JSON.parse(init.body as string) : undefined
      const call = { method: init?.method ?? "GET", path, query: new URLSearchParams(search), body }
      calls.push(call)
      const answer = answers[`${call.method} ${path}`] ?? otherwise
      return Promise.resolve(typeof answer === "function" ? answer(call) : answer)
    }),
  )
  return calls
}

/** Lets the page's requests, and the renders and requests they lead to, finish. */
export async function settle(times = 8) {
  for (let i = 0; i < times; i += 1) {
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0))
    })
  }
}

export async function click(target: HTMLElement) {
  act(() => target.click())
  await settle()
}

/** Types into a field React controls, which hears only the native setter and an input event. */
export function typeInto(field: HTMLInputElement, value: string) {
  act(() => {
    Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value")?.set?.call(field, value)
    field.dispatchEvent(new Event("input", { bubbles: true }))
  })
}

/** Puts the test page at `url` without loading it. */
export function openAt(url: string) {
  ;(window as typeof window & { happyDOM: { setURL: (url: string) => void } }).happyDOM.setURL(url)
}
