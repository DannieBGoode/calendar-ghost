/** The name a control must have: its own label, or the element that names it. */
export type AccessibleName = { "aria-label": string } | { "aria-labelledby": string }
