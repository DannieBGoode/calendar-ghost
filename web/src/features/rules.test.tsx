/* @vitest-environment happy-dom */

import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { act, createElement } from "react"
import { createRoot, type Root } from "react-dom/client"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import { RuleBuilder, RulesView } from "./rules"
import { StaticI18nProvider } from "@/i18n/provider"
import { pseudoI18n, testI18n, untranslatedText } from "@/i18n/testing"
import type { I18n } from "@/i18n/translator"
import type { ConnectedAccount, DiscoveredCalendar, OwnPlan, RuleSummary, RunOutcome } from "@/lib/api"
import type { ViewChange } from "@/lib/navigation"

;(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

function account(id: string): ConnectedAccount {
  return {
    id,
    display_name: `Account ${id}`,
    email: `${id}@example.test`,
    provider: "google",
    avatar_url: null,
    state: "connected",
    rule_count: 0,
    authorized_at: "2026-10-02T00:00:00Z",
    authorization_lapsed_at: null,
  }
}

// Source account: one writable calendar, one read-only.
const accountA = account("a")
const workA: DiscoveredCalendar = { id: "work-a", summary: "Work A", access_role: "owner", writable: true, primary: true }
const holidaysA: DiscoveredCalendar = { id: "holidays-a", summary: "Holidays A", access_role: "reader", writable: false, primary: false }

// Initial destination account: two writable calendars, one read-only.
const accountB = account("b")
const workB1: DiscoveredCalendar = { id: "work-b1", summary: "Work B1", access_role: "owner", writable: true, primary: true }
const holidaysB: DiscoveredCalendar = { id: "holidays-b", summary: "Holidays B", access_role: "reader", writable: false, primary: false }
const workB2: DiscoveredCalendar = { id: "work-b2", summary: "Work B2", access_role: "owner", writable: true, primary: false }

// A switch target with its own single writable calendar.
const accountD = account("d")
const workD1: DiscoveredCalendar = { id: "work-d1", summary: "Work D1", access_role: "owner", writable: true, primary: true }

// A switch target with no writable calendars at all.
const accountC = account("c")
const holidaysC: DiscoveredCalendar = { id: "holidays-c", summary: "Holidays C", access_role: "reader", writable: false, primary: true }

const calendarsByAccount: Record<string, DiscoveredCalendar[]> = {
  a: [workA, holidaysA],
  b: [workB1, holidaysB, workB2],
  c: [holidaysC],
  d: [workD1],
}

/** Account names, emails, calendar names, and the avatar initials derived from them. */
const FIXTURE_TEXT = [
  "Account a",
  "a@example.test",
  "Account b",
  "b@example.test",
  "Account c",
  "c@example.test",
  "Account d",
  "d@example.test",
  "Work A",
  "Holidays A",
  "Work B1",
  "Holidays B",
  "Work B2",
  "Work D1",
  "Holidays C",
  "AA",
  "AB",
  "AC",
  "AD",
  // The literal title domain/services.py writes to Google Calendar for a Busy-Only tentative
  // event; it is data passed as a message parameter, never translated.
  "Busy (tentative)",
]

let container: HTMLDivElement
let root: Root | null = null

beforeEach(() => {
  container = document.createElement("div")
  document.body.append(container)
})

afterEach(() => {
  if (root) {
    act(() => root?.unmount())
    root = null
  }
  container.remove()
  vi.restoreAllMocks()
})

function renderBuilder(
  i18n: I18n,
  accounts: ConnectedAccount[] = [accountA, accountB, accountC, accountD],
  onCreated = vi.fn(),
  onCancel = vi.fn(),
) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  for (const [id, calendars] of Object.entries(calendarsByAccount)) {
    queryClient.setQueryData(["calendars", id], calendars)
  }
  root = createRoot(container)
  act(() => {
    root?.render(
      createElement(StaticI18nProvider, {
        i18n,
        children: createElement(
          QueryClientProvider,
          { client: queryClient },
          createElement(RuleBuilder, { accounts, onCreated, onCancel }),
        ),
      }),
    )
  })
  return container
}

function click(element: Element) {
  act(() => {
    element.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }))
  })
}

function selectOptions(id: string): HTMLOptionElement[] {
  return Array.from(container.querySelectorAll<HTMLOptionElement>(`#${id} option`))
}

function selectElement(id: string): HTMLSelectElement {
  return container.querySelector<HTMLSelectElement>(`#${id}`)!
}

/** Switches an AccountSelect combobox (scoped to its own wrapper) to the account at `targetId`. */
function switchAccount(triggerId: string, targetId: string) {
  const trigger = container.querySelector<HTMLButtonElement>(`#${triggerId}`)!
  const wrapper = trigger.closest<HTMLElement>(".account-select")!
  click(trigger)
  const options = Array.from(wrapper.querySelectorAll('[role="option"]'))
  const target = options.find((option) => option.textContent.includes(`Account ${targetId}`))
  if (!target) throw new Error(`No account option for ${targetId}`)
  click(target)
}

describe("RuleBuilder", () => {
  it("keeps read-only calendars selectable as Source Calendars", () => {
    renderBuilder(testI18n(), [accountA, accountB])

    const options = selectOptions("source-calendar")
    expect(options.map((option) => option.value)).toEqual([workA.id, holidaysA.id])
    expect(selectElement("source-calendar").getAttribute("aria-disabled")).toBeNull()
  })

  it("excludes read-only calendars from Destination options and never defaults to one", () => {
    renderBuilder(testI18n(), [accountA, accountB])

    const options = selectOptions("destination-calendar")
    expect(options.map((option) => option.value)).toEqual([workB1.id, workB2.id])
    expect(options.some((option) => option.value === holidaysB.id)).toBe(false)
    // The default destination (no explicit choice made yet) must be a writable calendar.
    expect(selectElement("destination-calendar").value).toBe(workB1.id)
  })

  it("refreshes destination options to the newly selected account's writable calendars", () => {
    renderBuilder(testI18n(), [accountA, accountB, accountD, accountC])

    expect(selectOptions("destination-calendar").map((option) => option.value)).toEqual([workB1.id, workB2.id])

    switchAccount("destination-account", "d")

    const options = selectOptions("destination-calendar")
    expect(options.map((option) => option.value)).toEqual([workD1.id])
    expect(selectElement("destination-calendar").value).toBe(workD1.id)
  })

  it("offers no destination and blocks submission for an account with no writable calendars", () => {
    renderBuilder(testI18n(), [accountA, accountB, accountD, accountC])

    switchAccount("destination-account", "c")

    const destinationSelect = selectElement("destination-calendar")
    expect(selectOptions("destination-calendar")).toHaveLength(0)
    // Still focusable, so keyboard users reach the status that explains why it is empty.
    expect(destinationSelect.disabled).toBe(false)
    expect(destinationSelect.getAttribute("aria-disabled")).toBe("true")
    expect(destinationSelect.value).toBe("")
    const status = container.querySelector("#destination-calendar-status")!
    expect(status.getAttribute("role")).toBe("status")
    expect(status.textContent).toBe("This account has no writable calendars to choose.")
    expect(destinationSelect.getAttribute("aria-describedby")).toBe("destination-calendar-status")

    const fetch = vi.spyOn(globalThis, "fetch")
    const submit = container.querySelector<HTMLButtonElement>('button[type="submit"]')!
    expect(submit.getAttribute("aria-disabled")).toBe("true")
    click(submit)
    expect(fetch).not.toHaveBeenCalled()
  })

  it("says who sees event details once the destination copies them", () => {
    renderBuilder(testI18n(), [accountA, accountB])

    const hint = container.querySelector("#privacy-policy-hint")!
    expect(selectElement("privacy-policy").getAttribute("aria-describedby")).toBe("privacy-policy-hint")
    expect(hint.textContent).toBe("Shown as “Busy”. Titles, descriptions, and locations stay private.")
    expect(hint.getAttribute("data-tone")).toBeNull()

    const privacy = selectElement("privacy-policy")
    act(() => {
      privacy.value = "copy_details"
      privacy.dispatchEvent(new Event("change", { bubbles: true }))
    })

    expect(hint.textContent).toBe(
      "Each event shows its title, description, and location to everyone who can see Work B1.",
    )
    expect(hint.getAttribute("data-tone")).toBe("attention")
  })

  it("names each policy checkbox by its title and describes it with its hint", () => {
    renderBuilder(testI18n(), [accountA, accountB])

    const allDay = container.querySelector<HTMLInputElement>("#sync-all-day")!
    const name = container.querySelector(`#${allDay.getAttribute("aria-labelledby")}`)
    const description = container.querySelector(`#${allDay.getAttribute("aria-describedby")}`)
    expect(name?.textContent).toBe("Sync all-day events")
    expect(description?.textContent).toBe("Turn this off to sync timed events only.")
  })

  it("keeps the builder open while the draft saves", async () => {
    vi.spyOn(globalThis, "fetch").mockReturnValue(new Promise(() => undefined))
    renderBuilder(testI18n(), [accountA, accountB])

    const cancel = Array.from(container.querySelectorAll("button")).find((button) => button.textContent === "Cancel")!
    expect(cancel.disabled).toBe(false)
    await act(async () => {
      container.querySelector("form")!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }))
      await new Promise((resolve) => setTimeout(resolve, 0))
    })

    expect(cancel.disabled).toBe(true)
    const submit = container.querySelector<HTMLButtonElement>('button[type="submit"]')!
    expect(submit.getAttribute("aria-busy")).toBe("true")
  })

  it("closes through Cancel without saving", () => {
    const onCancel = vi.fn()
    const fetch = vi.spyOn(globalThis, "fetch")
    renderBuilder(testI18n(), [accountA, accountB], vi.fn(), onCancel)

    const cancel = Array.from(container.querySelectorAll("button")).find((button) => button.textContent === "Cancel")!
    click(cancel)

    expect(onCancel).toHaveBeenCalledOnce()
    expect(fetch).not.toHaveBeenCalled()
  })
})

// A few seconds before "now", so `format.relative` resolves to the catalog's "just now".
const justNow = new Date(Date.now() - 10_000).toISOString()

const lastSync: RunOutcome = {
  completed_at: justNow,
  succeeded: true,
  full_run: false,
  created: 0,
  updated: 1,
  deleted: 0,
  conflicts: 0,
  checked_mappings: 1,
  drift: 0,
  failure_kind: null,
  failure_provider: null,
  last_succeeded_at: null,
}

function ruleSummary(id: string, overrides: Partial<RuleSummary>): RuleSummary {
  return {
    id,
    source: { connected_account_id: accountA.id, calendar_id: workA.id, calendar_name: workA.summary },
    destination: { connected_account_id: accountB.id, calendar_id: workB1.id, calendar_name: workB1.summary },
    privacy_policy: "busy_only",
    sync_all_day_events: true,
    tentative_events: "mark",
    unanswered_invitations: "wait",
    sync_birthdays: false,
    include_guest_list: false,
    state: "enabled",
    reprojection_required: false,
    stop_cause: null,
    effective_cadence: "instant",
    poll_every_minutes: 5,
    last_sync: lastSync,
    latest_preview: null,
    running: null,
    keeps_place: false,
    ...overrides,
  }
}

const RULE_ROWS: RuleSummary[] = [
  ruleSummary("enabled", {}),
  ruleSummary("stopped", {
    state: "degraded",
    destination: { connected_account_id: accountB.id, calendar_id: workB2.id, calendar_name: workB2.summary },
    last_sync: { ...lastSync, succeeded: false, failure_kind: "temporary", failure_provider: "google" },
  }),
  ruleSummary("previewed", {
    state: "dry_run_validated",
    destination: { connected_account_id: accountD.id, calendar_id: workD1.id, calendar_name: workD1.summary },
    latest_preview: { completed_at: justNow, eligible_events: 3, excluded_events: 1, recurring_series: 0, occurrence_changes: 0 },
  }),
  ruleSummary("syncing", {
    source: { connected_account_id: accountB.id, calendar_id: workB1.id, calendar_name: workB1.summary },
    destination: { connected_account_id: accountA.id, calendar_id: workA.id, calendar_name: workA.summary },
    running: { kind: "sync", started_at: justNow, handling: null, total: 8, done: 2, stage: null },
  }),
  ruleSummary("draft", {
    state: "draft",
    source: { connected_account_id: accountD.id, calendar_id: workD1.id, calendar_name: workD1.summary },
    last_sync: null,
  }),
]

function jsonResponse(body: unknown): Response {
  return { ok: true, status: 200, json: () => Promise.resolve(body) } as Response
}

/** Someone whose rules count past their plan's limit, so a rule they stop may not start again. */
const overTheLimit: OwnPlan = {
  basis: "plan",
  plan: { key: "free", name: "Free", on_default: true },
  limits: { rules: 1, connected_accounts: 1, integration_tokens: 0, sync_interval: "5_minutes" },
  rules_counted: 3,
  held_rules: 0,
  grace: null,
  rules: [],
  connected_accounts: 2,
  integration_tokens: 0,
  instant: false,
  poll_every_minutes: 5,
  may_connect_account: false,
  may_issue_token: false,
  over_rule_limit: true,
}

/** The own-plan answer when Plans cannot be read. */
const planUnreadable = { ok: false, status: 500, json: () => Promise.resolve({ detail: "database is locked" }) } as Response

async function renderRulesList(
  i18n: I18n,
  {
    rows = RULE_ROWS,
    accounts = [accountA, accountB, accountC, accountD],
    onViewChange = () => undefined,
    ownPlan = jsonResponse({}),
  }: { rows?: RuleSummary[]; accounts?: ConnectedAccount[]; onViewChange?: ViewChange; ownPlan?: Response } = {},
) {
  vi.stubGlobal("fetch", vi.fn((input: string | URL) => Promise.resolve(respond(String(input)))))
  function respond(url: string): Response {
    const path = url.split("?")[0] ?? ""
    if (path === "/api/v1/rules") return jsonResponse(rows)
    if (path === "/api/v1/accounts") return jsonResponse(accounts)
    if (path === "/api/v1/account/plan") return ownPlan
    const calendars = /^\/api\/v1\/accounts\/(.+)\/calendars$/.exec(path)
    if (calendars) return jsonResponse(calendarsByAccount[decodeURIComponent(calendars[1] ?? "")] ?? [])
    return jsonResponse({})
  }
  root = createRoot(container)
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  act(() => {
    root?.render(
      createElement(StaticI18nProvider, {
        i18n,
        children: createElement(
          QueryClientProvider,
          { client: queryClient },
          createElement(RulesView, { notice: null, createRule: false, onViewChange, onOpenRule: () => undefined, onOpenRulePreview: () => undefined }),
        ),
      }),
    )
  })
  for (let i = 0; i < 6; i += 1) {
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0))
    })
  }
  return container
}

/** Opens a rule's More actions menu and reads what its Pause item says. */
function pauseDescription(menuLabel: string) {
  const trigger = container.querySelector<HTMLButtonElement>(`[aria-label="${menuLabel}"]`)!
  click(trigger)
  const pause = [...trigger.closest(".overflow-menu")!.querySelectorAll("[role='menuitem']")].find(
    (item) => item.querySelector(".overflow-menu-label")?.textContent === "Pause rule",
  )
  return pause?.querySelector(".overflow-menu-description")?.textContent
}

describe("RulesView", () => {
  it("warns before pausing a held rule even though it does not count toward capacity", async () => {
    await renderRulesList(testI18n(), { rows: [ruleSummary("held", { state: "degraded", stop_cause: "plan_hold" })], ownPlan: jsonResponse({ ...overTheLimit, rules_counted: 1, held_rules: 1, over_rule_limit: false }) })
    expect(container.textContent).toContain("Held by your plan")
    expect(pauseDescription("More actions for Work A to Work B1")).toBe(
      "Stop writing to Work B1. Existing events stay; resuming needs a new preview. Your plan may not let this rule start again.",
    )
  })

  it("suppresses the held-rule Pause warning after a failed Plan read without disabling Pause", async () => {
    await renderRulesList(testI18n(), { rows: [ruleSummary("held", { state: "degraded", stop_cause: "plan_hold" })], ownPlan: planUnreadable })
    expect(pauseDescription("More actions for Work A to Work B1")).toBe(
      "Stop writing to Work B1. Existing events stay; resuming needs a new preview.",
    )
    const pause = [...container.querySelectorAll("[role=menuitem]")].find((item) => item.querySelector(".overflow-menu-label")?.textContent === "Pause rule")!
    expect(pause.getAttribute("aria-disabled")).not.toBe("true")
  })

  it("preserves modified clicks on the hold's next step", async () => {
    const onViewChange = vi.fn()
    await renderRulesList(testI18n(), { rows: [ruleSummary("held", { state: "degraded", stop_cause: "plan_hold" })], ownPlan: jsonResponse(overTheLimit), onViewChange })
    const link = container.querySelector('a[href="/settings/account#your-plan"]')!
    const event = new MouseEvent("click", { bubbles: true, cancelable: true, ctrlKey: true })
    act(() => { link.dispatchEvent(event) })
    expect(event.defaultPrevented).toBe(false)
    expect(onViewChange).not.toHaveBeenCalled()
  })

  it("warns before pausing a counted rule when held rules wait within the limit", async () => {
    await renderRulesList(testI18n(), { ownPlan: jsonResponse({ ...overTheLimit, rules_counted: 1, held_rules: 2, over_rule_limit: false }) })
    expect(pauseDescription("More actions for Work A to Work B1")).toContain("Your plan may not let this rule start again.")
  })

  it.each([false, true])("shows a neutral hold before account recovery (lapsed: %s)", async (lapsed) => {
    const held = ruleSummary("held", { state: "degraded", stop_cause: "plan_hold" })
    await renderRulesList(testI18n(), { rows: [held], accounts: [accountA, { ...accountB, authorization_lapsed_at: lapsed ? justNow : null }], ownPlan: jsonResponse({ ...overTheLimit, over_rule_limit: false, rules_counted: 1, held_rules: 1 }) })
    expect(container.textContent).toContain("Held by your plan")
    expect([...container.querySelectorAll("span")].find((span) => span.textContent.trim() === "Held by your plan")?.classList.contains("bg-muted")).toBe(true)
    expect(container.textContent).toContain("Resumes by itself when your plan has room.")
    const next = [...container.querySelectorAll("a")].filter((a) => a.textContent === "Choose which rules sync")
    expect(next).toHaveLength(1)
    expect(next[0]?.getAttribute("href")).toBe("/settings/account#your-plan")
    expect(container.textContent).not.toMatch(/Preview to restart|Synchronization stopped|Reauthorize account/)
    click(container.querySelector("button[aria-haspopup=menu]")!)
    const menu = container.querySelector("[role=menu]")!
    expect(menu.textContent).toContain("Preview")
    expect(menu.textContent).toContain("Pause rule")
    expect(menu.textContent).not.toMatch(/Sync now|Reconcile now/)
  })

  it.each(["plans_off", "administrator", "unlimited"])("omits the keep step pending release with %s", async (basis) => {
    await renderRulesList(testI18n(), { rows: [ruleSummary("held", { state: "degraded", stop_cause: "plan_hold" })], ownPlan: jsonResponse({ ...overTheLimit, basis: basis === "unlimited" ? "plan" : basis, limits: basis === "unlimited" ? { ...overTheLimit.limits, rules: null } : null, held_rules: 1 }) })
    expect(container.textContent).toContain("Resumes at the next scheduled check.")
    expect(container.textContent).not.toContain("Choose which rules sync")
    expect(container.querySelector('a[href="/settings/account#your-plan"]')).toBeNull()
  })

  it("keeps a link to Your plan Retry when the Plan read fails", async () => {
    await renderRulesList(testI18n(), { rows: [ruleSummary("held", { state: "degraded", stop_cause: "plan_hold" })], ownPlan: planUnreadable })
    expect(container.querySelector('a[href="/settings/account#your-plan"]')?.textContent).toBe("See your plan")
    expect(container.textContent).not.toContain("Preview to restart")
  })

  it("shows each rule row's run, status, and next step", async () => {
    await renderRulesList(testI18n())
    const text = container.textContent
    expect(text).toContain("Last synced just now")
    expect(text).toContain("Last sync failed just now: Google Calendar was temporarily unavailable")
    expect(text).toContain("Previewed just now: 3 events will appear in Work D1, 1 excluded.")
    // A previewed rule starts only from its preview, so its row leads there.
    expect(text).toContain("Ready to startReview and start")
    expect(text).not.toContain("Start syncing")
    expect(text).toMatch(/2 of 8 checked · Running for \d+ s · It keeps running if you leave this page\./)
    expect(text).toContain("Preview to restart")
    expect(container.querySelector('[aria-label="More actions for Work A to Work B1"]')).not.toBeNull()
  })

  it("sends a rule an expired Google account stopped to that account in Settings", async () => {
    const lapsed = { ...accountB, authorization_lapsed_at: justNow }
    const stopped = ruleSummary("stopped", {
      state: "degraded",
      last_sync: { ...lastSync, succeeded: false, failure_kind: "authentication", failure_provider: "google" },
    })
    const onViewChange = vi.fn()
    await renderRulesList(testI18n(), { rows: [stopped], accounts: [accountA, lapsed], onViewChange })

    expect(container.textContent).not.toContain("Preview to restart")
    expect(container.querySelector(".rule-note")?.textContent).toBe(
      `Synchronization stopped: ${lapsed.email} must be reauthorized before this rule can run.`,
    )
    const link = [...container.querySelectorAll("a")].find((anchor) => anchor.textContent === "Reauthorize account")
    expect(link?.getAttribute("href")).toBe("/settings/connections?account=b")
    click(link!)
    expect(onViewChange).toHaveBeenCalledWith("settings", { search: "?account=b", settingsTab: "connections" })
  })

  function createButton(): HTMLButtonElement {
    return [...container.querySelectorAll("button")].find((item) => item.textContent.includes("Create sync rule"))!
  }

  it("says beside Create sync rule how many rules the plan lets sync, before a rule is built, and keeps it available at the limit, since creating is never limited", async () => {
    await renderRulesList(testI18n(), { ownPlan: jsonResponse(overTheLimit) })
    expect(createButton().disabled).toBe(false)
    expect(createButton().getAttribute("aria-disabled")).toBeNull()
    const note = document.getElementById(createButton().getAttribute("aria-describedby") ?? "")
    expect(note?.textContent).toBe("Your plan lets 1 rule sync at once. See your plan")
    expect(note?.className).toBe("action-hint")
    expect(note?.querySelector("a")?.getAttribute("href")).toBe("/settings/account#your-plan")
  })

  it.each([
    ["names no plan", jsonResponse({})],
    ["cannot be read", planUnreadable],
    ["sets no rule limit", jsonResponse({ ...overTheLimit, limits: { ...overTheLimit.limits, rules: null }, over_rule_limit: false })],
  ])("adds no note beside Create sync rule when the own plan %s", async (_case, ownPlan) => {
    await renderRulesList(testI18n(), { ownPlan })
    expect(container.querySelector(".heading-action .action-hint")).toBeNull()
    expect(createButton().getAttribute("aria-describedby")).toBeNull()
  })

  it("keeps only the way to connect an account beside Create sync rule while none is connected", async () => {
    await renderRulesList(testI18n(), { accounts: [], rows: [], ownPlan: jsonResponse(overTheLimit) })
    expect([...container.querySelectorAll(".heading-action .action-hint")].map((hint) => hint.id)).toEqual(["create-rule-hint"])
  })

  it("has no untranslated text in the note beside Create sync rule", async () => {
    await renderRulesList(pseudoI18n(), { ownPlan: jsonResponse(overTheLimit) })
    expect(container.querySelector(".heading-action .action-hint")).not.toBeNull()
    expect(untranslatedText(container, FIXTURE_TEXT)).toEqual([])
  })

  it("warns in Pause when the plan may not let any stopped rule start again", async () => {
    await renderRulesList(testI18n(), { ownPlan: jsonResponse(overTheLimit) })
    expect(pauseDescription("More actions for Work A to Work B1")).toBe(
      "Stop writing to Work B1. Existing events stay; resuming needs a new preview. Your plan may not let this rule start again.",
    )
    // Warning eligibility is separate from capacity: an ordinary stopped rule may also be refused on Start.
    expect(pauseDescription("More actions for Work A to Work B2")).toBe(
      "Stop writing to Work B2. Existing events stay; resuming needs a new preview. Your plan may not let this rule start again.",
    )
  })

  it("warns in Pause for a rule stopped only until its account is reauthorized, which still counts", async () => {
    const lapsed = { ...accountB, authorization_lapsed_at: justNow }
    const stopped = ruleSummary("stopped", {
      state: "degraded",
      stop_cause: "lapsed_authorization",
      last_sync: { ...lastSync, succeeded: false, failure_kind: "authentication", failure_provider: "google" },
    })
    await renderRulesList(testI18n(), { rows: [stopped], accounts: [accountA, lapsed], ownPlan: jsonResponse(overTheLimit) })
    expect(pauseDescription("More actions for Work A to Work B1")).toBe(
      "Stop writing to Work B1. Existing events stay; resuming needs a new preview. Your plan may not let this rule start again.",
    )
  })

  it.each([
    ["names no plan", jsonResponse({})],
    ["cannot be read", planUnreadable],
  ])("says nothing about the plan in Pause when the own plan %s", async (_case, ownPlan) => {
    await renderRulesList(testI18n(), { ownPlan })
    expect(pauseDescription("More actions for Work A to Work B1")).toBe(
      "Stop writing to Work B1. Existing events stay; resuming needs a new preview.",
    )
  })

  describe("a previewed rule the plan will not let start", () => {
    /** At the rule limit, but not past it: one more rule may not start. */
    const atTheLimit: OwnPlan = { ...overTheLimit, rules_counted: 1, over_rule_limit: false }
    const REFUSAL = "Your plan lets 1 rule sync. Pause or remove it to start this rule."

    function previewedRow(): HTMLElement {
      return container.querySelector<HTMLElement>("#rule-previewed-name")!.closest("li")!
    }

    it("says why it cannot start, with a link to Your plan, instead of Ready to start", async () => {
      await renderRulesList(testI18n(), { ownPlan: jsonResponse(atTheLimit) })
      const row = previewedRow()
      expect(row.querySelector(".rule-actions")?.textContent).toContain("PreviewedReview and start")
      expect(row.textContent).not.toContain("Ready to start")
      const note = row.querySelector<HTMLElement>("#rule-previewed-preview")!
      expect(note.textContent).toBe(`${REFUSAL} See your plan`)
      expect(note.querySelector("a")?.getAttribute("href")).toBe("/settings/account#your-plan")
      // Review and start still leads to the preview, and says why first.
      const review = [...row.querySelectorAll("a")].find((anchor) => anchor.textContent === "Review and start")!
      expect(review.getAttribute("aria-describedby")).toBe("rule-previewed-name rule-previewed-preview")
    })

    it("reads Ready to start when it keeps a replaced rule's place, which starts whatever the limit", async () => {
      const rows = RULE_ROWS.map((row) => (row.id === "previewed" ? { ...row, keeps_place: true } : row))
      await renderRulesList(testI18n(), { rows, ownPlan: jsonResponse(atTheLimit) })
      expect(previewedRow().textContent).toContain("Ready to startReview and start")
      expect(previewedRow().textContent).not.toContain(REFUSAL)
    })

    it.each([
      ["has room", jsonResponse({ ...atTheLimit, rules_counted: 0 })],
      ["names no plan", jsonResponse({})],
      ["cannot be read", planUnreadable],
    ])("reads Ready to start when the own plan %s", async (_case, ownPlan) => {
      await renderRulesList(testI18n(), { ownPlan })
      expect(previewedRow().textContent).toContain("Ready to startReview and start")
      expect(previewedRow().textContent).toContain("Previewed just now: 3 events will appear in Work D1, 1 excluded.")
    })

    it("has no untranslated text", async () => {
      await renderRulesList(pseudoI18n(), { ownPlan: jsonResponse(atTheLimit) })
      expect(untranslatedText(container, FIXTURE_TEXT)).toEqual([])
    })
  })

  it("has no untranslated text in Pause's plan note", async () => {
    const i18n = pseudoI18n()
    await renderRulesList(i18n, { ownPlan: jsonResponse(overTheLimit) })
    for (const menu of container.querySelectorAll('[aria-haspopup="menu"]')) click(menu)
    expect(container.textContent).toContain(i18n.t("common.plan.mayNotRestart"))
    expect(untranslatedText(container, FIXTURE_TEXT)).toEqual([])
  })

  it("has no untranslated text in rule rows, their status, and their commands", async () => {
    await renderRulesList(pseudoI18n())
    const menus = container.querySelectorAll('[aria-haspopup="menu"]')
    expect(menus.length).toBeGreaterThan(0)
    for (const menu of menus) click(menu)
    expect(container.querySelectorAll('[role="menuitem"]').length).toBeGreaterThan(0)
    expect(untranslatedText(container, FIXTURE_TEXT)).toEqual([])
  })
})
