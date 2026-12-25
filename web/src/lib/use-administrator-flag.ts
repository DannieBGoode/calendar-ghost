import { queryOptions, useQuery } from "@tanstack/react-query"

import { api } from "@/lib/api"

/** Installation Health, reread each minute, for People's card and the flag that leads there. */
export const INSTALLATION_HEALTH_QUERY = queryOptions({
  queryKey: ["installation-health"],
  queryFn: api.installationHealth,
  refetchInterval: 60_000,
})

/**
 * Whether something only the administrator can fix needs them: a stalled scheduler, or a likely
 * cause Installation Health suggests. People's own problems never raise it. Shares Installation
 * Health's query with People, so both always agree.
 */
export function useAdministratorFlag(enabled: boolean): boolean {
  const health = useQuery({ ...INSTALLATION_HEALTH_QUERY, enabled })
  const report = health.data
  return enabled && report !== undefined && (report.hints.length > 0 || report.incidents.length > 0)
}
