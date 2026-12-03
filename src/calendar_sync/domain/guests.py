"""Guest identities shown as text in a Details Projection."""

from __future__ import annotations

from dataclasses import dataclass

# The same description goes to plain-text and HTML-capable calendars. Keep guest-supplied
# characters from being interpreted as markup, and each guest on a single line.
_TEXT = str.maketrans({"<": "\u2039", ">": "\u203a"})


@dataclass(frozen=True, slots=True, order=True)
class Guest:
    email: str
    name: str = ""

    @classmethod
    def from_values(cls, email: object, name: object) -> Guest | None:
        address = email.strip().lower() if isinstance(email, str) else ""
        if not address or any(character.isspace() for character in address):
            return None
        display_name = " ".join(name.split()) if isinstance(name, str) else ""
        return cls(address, display_name)

    def description_line(self) -> str:
        email = self.email.translate(_TEXT)
        return f"{self.name.translate(_TEXT)} ({email})" if self.name else email


def with_guest_list(description: str, guests: tuple[Guest, ...]) -> str:
    if not guests:
        return description
    section = "\n".join(("Guests", *(guest.description_line() for guest in guests)))
    return f"{description}\n\n{section}" if description else section
