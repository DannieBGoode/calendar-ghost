import { describe, expect, it } from "vitest"

import { testI18n } from "@/i18n/testing"
import {
  policyChanged,
  policyChangeConsequences,
  removalConfirmLabel,
  removalConsequence,
  removalOutcome,
  replacementConfirmLabel,
  ruleStateLabel,
  runOutcomeSummary,
} from "./rule-change"

const i18n = testI18n()

const responses = { tentative_events: "mark", unanswered_invitations: "as_tentative", sync_birthdays: false, include_guest_list: false } as const
const busy = { privacy_policy: "busy_only", sync_all_day_events: true, ...responses } as const
const details = { privacy_policy: "copy_details", sync_all_day_events: true, ...responses } as const

describe("policy change consequences", () => {
  it("test_policy_edit_ends_automatic_plan_release", () => {
    const lines = policyChangeConsequences(i18n, { state: "degraded", stopCause: "plan_hold", current: busy, next: details, mappingCount: 3, destination: "Work" })
    expect(lines[0]).toBe("The plan hold ends. This rule will no longer resume by itself. Preview it, then start it within your plan's rule limit.")
    const ordinary = policyChangeConsequences(i18n, { state: "degraded", stopCause: null, current: busy, next: details, mappingCount: 3, destination: "Work" })
    expect(ordinary[0]).toBe(i18n.t("ruleDetails.change.state.degraded"))
    const paused = policyChangeConsequences(i18n, { state: "paused", stopCause: null, current: busy, next: details, mappingCount: 3, destination: "Work" })
    expect(paused[0]).toBe(i18n.t("ruleDetails.change.state.paused"))
  })

  it("detects changes", () => {
    expect(policyChanged(busy, busy)).toBe(false)
    expect(policyChanged(busy, details)).toBe(true)
    expect(policyChanged(busy, { ...busy, sync_all_day_events: false })).toBe(true)
    expect(policyChanged(busy, { ...busy, tentative_events: "skip" })).toBe(true)
    expect(policyChanged(busy, { ...busy, unanswered_invitations: "wait" })).toBe(true)
    expect(policyChanged(busy, { ...busy, sync_birthdays: true })).toBe(true)
  })

  it("explains what turning birthdays on or off does to the destination", () => {
    const change = (current: typeof busy | typeof syncing, next: typeof busy | typeof syncing) =>
      policyChangeConsequences(testI18n(), { state: "enabled", current, next, mappingCount: 3, destination: "Work" })
    const syncing = { ...busy, sync_birthdays: true }

    expect(change(busy, syncing)).toContain("Your contacts' birthdays will be added to Work on the next run.")
    expect(change(syncing, busy)).toContain("Birthday projections in Work will be deleted on the next run.")
  })

  it("warns before exposing event details", () => {
    const lines = policyChangeConsequences(testI18n(), {
      state: "enabled",
      current: busy,
      next: details,
      mappingCount: 37,
      destination: "Family",
    })
    expect(lines[0]).toBe("Synchronization pauses now. Preview the rule, then enable it again.")
    expect(lines).toContain(
      "37 existing projections in Family will show event titles, descriptions, and locations after the next run, to anyone who can see Family.",
    )
    expect(lines.at(-1)).toBe("Nothing changes in your calendars until the rule is enabled again.")
  })

  it("explains redaction and all-day exclusion", () => {
    const lines = policyChangeConsequences(testI18n(), {
      state: "draft",
      current: details,
      next: { ...busy, sync_all_day_events: false },
      mappingCount: 1,
      destination: "Work",
    })
    expect(lines[0]).toBe("The rule returns to draft. Preview it before enabling it.")
    expect(lines).toContain(
      "1 existing projection in Work will be rewritten as “Busy”, removing titles, descriptions, and locations.",
    )
    expect(lines).toContain("All-day projections in Work will be deleted on the next run.")
  })

  it("describes paused and degraded rules and newly included all-day events", () => {
    const paused = policyChangeConsequences(testI18n(), {
      state: "paused",
      current: { ...busy, sync_all_day_events: false },
      next: busy,
      mappingCount: 0,
      destination: "Work",
    })
    expect(paused[0]).toBe("The rule stays paused. Preview it before enabling it again.")
    expect(paused).toContain("All-day source events will be added to Work on the next run.")
    const [degraded] = policyChangeConsequences(testI18n(), {
      state: "degraded",
      current: busy,
      next: { ...busy, sync_all_day_events: false },
      mappingCount: 0,
      destination: "Work",
    })
    expect(degraded).toBe(
      "The rule stays stopped until recovery. Its recovery preview also validates the new policy.",
    )
  })

  it("mentions future projections when nothing is mapped yet", () => {
    const lines = policyChangeConsequences(testI18n(), {
      state: "draft",
      current: busy,
      next: details,
      mappingCount: 0,
      destination: "Family",
    })
    expect(lines).toContain(
      "New projections in Family will show event titles, descriptions, and locations to anyone who can see it.",
    )
  })
})

describe("rule removal copy", () => {
  it("names the destructive effect", () => {
    expect(removalConfirmLabel(i18n, "delete", 37)).toBe("Remove rule and delete 37 projections")
    expect(removalConfirmLabel(i18n, "detach", 1)).toBe("Remove rule and keep 1 event")
    expect(removalConfirmLabel(i18n, "delete", 0)).toBe("Remove rule")
    expect(removalConsequence(i18n, "delete", 2, "Family")).toBe(
      "2 projections this rule wrote will be deleted from Family. Source events are not changed. Any event whose ownership cannot be verified is left in place. This cannot be undone.",
    )
    expect(removalConsequence(i18n, "detach", 2, "Family")).toBe(
      "2 projections stay in Family as ordinary events that are no longer updated or deleted. This cannot be undone.",
    )
  })
})

describe("rule replacement copy", () => {
  it("names what happens to existing projections", () => {
    expect(replacementConfirmLabel(i18n, "delete", 37)).toBe("Replace rule and delete 37 projections")
    expect(replacementConfirmLabel(i18n, "detach", 1)).toBe("Replace rule and keep 1 event")
    expect(replacementConfirmLabel(i18n, "delete", 0)).toBe("Replace rule")
  })
})

describe("state and outcome labels", () => {
  it("labels removal in progress", () => {
    expect(ruleStateLabel(i18n, "disabled")).toBe("Removal incomplete")
    expect(ruleStateLabel(i18n, "dry_run_validated")).toBe("Ready to start")
    expect(ruleStateLabel(i18n, "some_new_state")).toBe("some new state")
  })

  it("summarizes outcomes without provider detail", () => {
    expect(runOutcomeSummary(i18n, null, "sync")).toBe("Not run yet")
    const base = {
      completed_at: "2026-09-28T10:00:00+00:00",
      succeeded: true,
      full_run: false,
      created: 2,
      updated: 1,
      deleted: 0,
      conflicts: 0,
      checked_mappings: 42,
      drift: 0,
      failure_kind: null,
      failure_provider: null,
      last_succeeded_at: null,
    }
    expect(runOutcomeSummary(i18n, base, "sync")).toBe("Succeeded: 2 created, 1 updated, 0 deleted")
    expect(runOutcomeSummary(i18n, { ...base, conflicts: 1 }, "sync")).toBe(
      "Succeeded: 2 created, 1 updated, 0 deleted, 1 conflict",
    )
    expect(runOutcomeSummary(i18n, base, "reconciliation")).toBe("All 42 projections matched their sources")
    expect(runOutcomeSummary(i18n, { ...base, drift: 3 }, "reconciliation")).toBe(
      "Checked 42 projections: 3 differences found; none were changed",
    )
    expect(runOutcomeSummary(i18n, { ...base, drift: 1 }, "reconciliation")).toBe(
      "Checked 42 projections: 1 difference found; it was not changed",
    )
    // A conflict is not drift: nothing was compared wrongly, one event was blocked.
    expect(runOutcomeSummary(i18n, { ...base, conflicts: 1 }, "reconciliation")).toBe(
      "Checked 42 projections: 1 conflict blocked",
    )
    expect(runOutcomeSummary(i18n, { ...base, drift: 2, conflicts: 1 }, "reconciliation")).toBe(
      "Checked 42 projections: 2 differences found; none were changed. 1 conflict blocked",
    )
    expect(
      runOutcomeSummary(i18n, { ...base, succeeded: false, failure_kind: "authentication", failure_provider: "google" }, "sync"),
    ).toBe("Failed: Authorization for Google Calendar expired")
    expect(
      runOutcomeSummary(i18n, { ...base, succeeded: false, failure_kind: "authorization", failure_provider: "outlook" }, "sync"),
    ).toBe("Failed: Access to Outlook was denied")
    expect(runOutcomeSummary(i18n, { ...base, succeeded: false, failure_kind: "temporary" }, "sync")).toBe(
      "Failed: The calendar provider was temporarily unavailable",
    )
    expect(
      runOutcomeSummary(i18n, { ...base, succeeded: false, failure_kind: "infrastructure", failure_provider: "google" }, "sync"),
    ).toBe("Failed: Local synchronization failed")
  })
})

describe("rule removal outcome", () => {
  it("reports deleted and detached events", () => {
    expect(removalOutcome(i18n, { deleted: 3, detached: 0, conflicts: 0 }, "Family")).toEqual({
      attention: false,
      message: "The rule was removed. 3 projections were deleted from Family.",
    })
    expect(removalOutcome(i18n, { deleted: 0, detached: 1, conflicts: 0 }, "Family")).toEqual({
      attention: false,
      message: "The rule was removed. 1 event stays in Family as a Detached Event.",
    })
    expect(removalOutcome(i18n, { deleted: 0, detached: 0, conflicts: 0 }, "Family").message).toBe(
      "The rule was removed.",
    )
  })

  it("calls attention to events left because ownership could not be verified", () => {
    expect(removalOutcome(i18n, { deleted: 2, detached: 0, conflicts: 1 }, "Family")).toEqual({
      attention: true,
      message:
        "The rule was removed. 2 projections were deleted from Family. 1 event was left in Family because its ownership could not be verified. Review it in Activity under Blocked.",
    })
    expect(removalOutcome(i18n, { deleted: 0, detached: 0, conflicts: 2 }, "Family").message).toContain(
      "2 events were left in Family because their ownership could not be verified. Review them",
    )
  })
})
