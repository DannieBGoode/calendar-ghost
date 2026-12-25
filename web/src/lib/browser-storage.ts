/**
 * This browser's storage, or null when its policy blocks it: reading `window.localStorage` itself
 * then throws, so callers resolve it here rather than as a default argument outside their guard.
 */
export function browserStorage(): Storage | null {
  if (typeof window === "undefined") return null
  try {
    return window.localStorage
  } catch {
    return null
  }
}
