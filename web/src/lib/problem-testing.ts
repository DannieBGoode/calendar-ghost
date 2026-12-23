import type { ServerProblem } from "@/lib/api"

/** What a problem says about where it happened and what to do, for tests that do not look at it. */
export const NO_GUIDANCE: Pick<ServerProblem, "rule_name" | "side" | "calendar" | "step" | "action"> = {
  rule_name: null,
  side: null,
  calendar: null,
  step: null,
  action: "Open Calendar Ghost to see what happened.",
}
