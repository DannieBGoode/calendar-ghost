import { useQueryClient, type QueryClient } from "@tanstack/react-query"

import { RULE_CHANGE_QUERIES, rulePreviewKey } from "@/lib/use-rule-commands"

/** Reads a changed rule again, and every view a rule change affects. */
export async function refreshRule(queryClient: QueryClient, ruleId: string) {
  await Promise.all(
    [...RULE_CHANGE_QUERIES, ["rule", ruleId]].map((queryKey) => queryClient.invalidateQueries({ queryKey })),
  )
}

/** Refreshes a rule that changed in place, and forgets its preview. */
export function useRuleInvalidation(ruleId: string) {
  const queryClient = useQueryClient()
  return async () => {
    queryClient.removeQueries({ queryKey: rulePreviewKey(ruleId) })
    await refreshRule(queryClient, ruleId)
  }
}

/** Forgets a rule that no longer exists and refreshes every view a rule change affects. */
export function useRuleExit(ruleId: string) {
  const queryClient = useQueryClient()
  return async () => {
    queryClient.removeQueries({ queryKey: ["rule", ruleId] })
    queryClient.removeQueries({ queryKey: rulePreviewKey(ruleId) })
    await Promise.all(
      RULE_CHANGE_QUERIES.map((queryKey) => queryClient.invalidateQueries({ queryKey })),
    )
  }
}
