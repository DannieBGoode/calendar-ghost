import { REPO_URL } from "../links"

/** Builds the image from source, since none is published. */
export const SELF_HOST_COMMANDS = [
  `git clone ${REPO_URL}.git && cd calendar-ghost`,
  "cp .env.example .env",
  "docker compose up -d --build",
] as const
