"""Windows time zone names, as Outlook gives them, and the IANA names the domain uses.

The table is the Unicode CLDR `windowsZones.xml` mapping for territory 001, the zone each Windows
name stands for (https://github.com/unicode-org/cldr/blob/main/common/supplemental/windowsZones.xml,
Unicode License v3, Copyright (c) 1991-2026 Unicode, Inc.). A series keeps its local time across
daylight saving only in its own zone, so a zone this table cannot name is unsupported rather than
replaced by UTC (ADR 0034).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from functools import cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

WINDOWS_ZONES: dict[str, str] = {
    "Dateline Standard Time": "Etc/GMT+12",
    "UTC-11": "Etc/GMT+11",
    "Aleutian Standard Time": "America/Adak",
    "Hawaiian Standard Time": "Pacific/Honolulu",
    "Marquesas Standard Time": "Pacific/Marquesas",
    "Alaskan Standard Time": "America/Anchorage",
    "UTC-09": "Etc/GMT+9",
    "Pacific Standard Time (Mexico)": "America/Tijuana",
    "UTC-08": "Etc/GMT+8",
    "Pacific Standard Time": "America/Los_Angeles",
    "US Mountain Standard Time": "America/Phoenix",
    "Mountain Standard Time (Mexico)": "America/Mazatlan",
    "Mountain Standard Time": "America/Denver",
    "British Columbia Standard Time": "America/Vancouver",
    "Yukon Standard Time": "America/Whitehorse",
    "Alberta Standard Time": "America/Edmonton",
    "Central America Standard Time": "America/Guatemala",
    "Central Standard Time": "America/Chicago",
    "Easter Island Standard Time": "Pacific/Easter",
    "Central Standard Time (Mexico)": "America/Mexico_City",
    "Canada Central Standard Time": "America/Regina",
    "Manitoba Standard Time": "America/Winnipeg",
    "SA Pacific Standard Time": "America/Bogota",
    "Eastern Standard Time (Mexico)": "America/Cancun",
    "Eastern Standard Time": "America/New_York",
    "Haiti Standard Time": "America/Port-au-Prince",
    "Cuba Standard Time": "America/Havana",
    "US Eastern Standard Time": "America/Indianapolis",
    "Turks And Caicos Standard Time": "America/Grand_Turk",
    "Paraguay Standard Time": "America/Asuncion",
    "Atlantic Standard Time": "America/Halifax",
    "Venezuela Standard Time": "America/Caracas",
    "Central Brazilian Standard Time": "America/Cuiaba",
    "SA Western Standard Time": "America/La_Paz",
    "Pacific SA Standard Time": "America/Santiago",
    "Newfoundland Standard Time": "America/St_Johns",
    "Tocantins Standard Time": "America/Araguaina",
    "E. South America Standard Time": "America/Sao_Paulo",
    "SA Eastern Standard Time": "America/Cayenne",
    "Argentina Standard Time": "America/Buenos_Aires",
    "Greenland Standard Time": "America/Godthab",
    "Montevideo Standard Time": "America/Montevideo",
    "Magallanes Standard Time": "America/Punta_Arenas",
    "Saint Pierre Standard Time": "America/Miquelon",
    "Bahia Standard Time": "America/Bahia",
    "UTC-02": "Etc/GMT+2",
    "Azores Standard Time": "Atlantic/Azores",
    "Cape Verde Standard Time": "Atlantic/Cape_Verde",
    "UTC": "Etc/UTC",
    "GMT Standard Time": "Europe/London",
    "Greenwich Standard Time": "Atlantic/Reykjavik",
    "Sao Tome Standard Time": "Africa/Sao_Tome",
    "Morocco Standard Time": "Africa/Casablanca",
    "W. Europe Standard Time": "Europe/Berlin",
    "Central Europe Standard Time": "Europe/Budapest",
    "Romance Standard Time": "Europe/Paris",
    "Central European Standard Time": "Europe/Warsaw",
    "W. Central Africa Standard Time": "Africa/Lagos",
    "Jordan Standard Time": "Asia/Amman",
    "GTB Standard Time": "Europe/Bucharest",
    "Middle East Standard Time": "Asia/Beirut",
    "Egypt Standard Time": "Africa/Cairo",
    "E. Europe Standard Time": "Europe/Chisinau",
    "Syria Standard Time": "Asia/Damascus",
    "West Bank Standard Time": "Asia/Hebron",
    "South Africa Standard Time": "Africa/Johannesburg",
    "FLE Standard Time": "Europe/Kiev",
    "Israel Standard Time": "Asia/Jerusalem",
    "South Sudan Standard Time": "Africa/Juba",
    "Kaliningrad Standard Time": "Europe/Kaliningrad",
    "Sudan Standard Time": "Africa/Khartoum",
    "Libya Standard Time": "Africa/Tripoli",
    "Namibia Standard Time": "Africa/Windhoek",
    "Arabic Standard Time": "Asia/Baghdad",
    "Turkey Standard Time": "Europe/Istanbul",
    "Arab Standard Time": "Asia/Riyadh",
    "Belarus Standard Time": "Europe/Minsk",
    "Russian Standard Time": "Europe/Moscow",
    "E. Africa Standard Time": "Africa/Nairobi",
    "Iran Standard Time": "Asia/Tehran",
    "Arabian Standard Time": "Asia/Dubai",
    "Astrakhan Standard Time": "Europe/Astrakhan",
    "Azerbaijan Standard Time": "Asia/Baku",
    "Russia Time Zone 3": "Europe/Samara",
    "Mauritius Standard Time": "Indian/Mauritius",
    "Saratov Standard Time": "Europe/Saratov",
    "Georgian Standard Time": "Asia/Tbilisi",
    "Volgograd Standard Time": "Europe/Volgograd",
    "Caucasus Standard Time": "Asia/Yerevan",
    "Afghanistan Standard Time": "Asia/Kabul",
    "West Asia Standard Time": "Asia/Tashkent",
    "Ekaterinburg Standard Time": "Asia/Yekaterinburg",
    "Pakistan Standard Time": "Asia/Karachi",
    "Qyzylorda Standard Time": "Asia/Qyzylorda",
    "India Standard Time": "Asia/Calcutta",
    "Sri Lanka Standard Time": "Asia/Colombo",
    "Nepal Standard Time": "Asia/Katmandu",
    "Central Asia Standard Time": "Asia/Bishkek",
    "Bangladesh Standard Time": "Asia/Dhaka",
    "Omsk Standard Time": "Asia/Omsk",
    "Myanmar Standard Time": "Asia/Rangoon",
    "SE Asia Standard Time": "Asia/Bangkok",
    "Altai Standard Time": "Asia/Barnaul",
    "W. Mongolia Standard Time": "Asia/Hovd",
    "North Asia Standard Time": "Asia/Krasnoyarsk",
    "N. Central Asia Standard Time": "Asia/Novosibirsk",
    "Tomsk Standard Time": "Asia/Tomsk",
    "China Standard Time": "Asia/Shanghai",
    "North Asia East Standard Time": "Asia/Irkutsk",
    "Singapore Standard Time": "Asia/Singapore",
    "W. Australia Standard Time": "Australia/Perth",
    "Taipei Standard Time": "Asia/Taipei",
    "Ulaanbaatar Standard Time": "Asia/Ulaanbaatar",
    "Aus Central W. Standard Time": "Australia/Eucla",
    "Transbaikal Standard Time": "Asia/Chita",
    "Tokyo Standard Time": "Asia/Tokyo",
    "North Korea Standard Time": "Asia/Pyongyang",
    "Korea Standard Time": "Asia/Seoul",
    "Yakutsk Standard Time": "Asia/Yakutsk",
    "Cen. Australia Standard Time": "Australia/Adelaide",
    "AUS Central Standard Time": "Australia/Darwin",
    "E. Australia Standard Time": "Australia/Brisbane",
    "AUS Eastern Standard Time": "Australia/Sydney",
    "West Pacific Standard Time": "Pacific/Port_Moresby",
    "Tasmania Standard Time": "Australia/Hobart",
    "Vladivostok Standard Time": "Asia/Vladivostok",
    "Lord Howe Standard Time": "Australia/Lord_Howe",
    "Bougainville Standard Time": "Pacific/Bougainville",
    "Russia Time Zone 10": "Asia/Srednekolymsk",
    "Magadan Standard Time": "Asia/Magadan",
    "Norfolk Standard Time": "Pacific/Norfolk",
    "Sakhalin Standard Time": "Asia/Sakhalin",
    "Central Pacific Standard Time": "Pacific/Guadalcanal",
    "Russia Time Zone 11": "Asia/Kamchatka",
    "New Zealand Standard Time": "Pacific/Auckland",
    "UTC+12": "Etc/GMT-12",
    "Fiji Standard Time": "Pacific/Fiji",
    "Chatham Islands Standard Time": "Pacific/Chatham",
    "UTC+13": "Etc/GMT-13",
    "Tonga Standard Time": "Pacific/Tongatapu",
    "Samoa Standard Time": "Pacific/Apia",
    "Line Islands Standard Time": "Pacific/Kiritimati",
}
"""The IANA zone CLDR gives each Windows time zone name for territory 001."""

# How far ahead an IANA zone must keep the same offsets as a Windows zone's to be written as it.
EQUIVALENCE_YEARS = 3


def iana_zone(name: str | None) -> str | None:
    """The IANA zone a Windows or IANA name stands for; None for Outlook's legacy custom zones
    and any name neither table knows."""
    if not name:
        return None
    if name in WINDOWS_ZONES:
        return WINDOWS_ZONES[name]
    return name if _loadable(name) else None


def windows_zone(iana: str, during: tuple[datetime, datetime] | None = None) -> str | None:
    """The Windows zone to write a series in so it keeps `iana`'s local time: the one CLDR maps
    to it, else one whose zone keeps the same UTC offsets for the next years and, given the
    series' lifetime `during`, at every moment of it; else None."""
    for windows, mapped in WINDOWS_ZONES.items():
        if mapped == iana:
            return windows
    if not _loadable(iana):
        return None
    signature = _offsets(iana)
    return next(
        (
            windows
            for windows, mapped in WINDOWS_ZONES.items()
            if _offsets(mapped) == signature
            and (during is None or _same_offsets(iana, mapped, *during))
        ),
        None,
    )


@cache
def _same_offsets(first: str, second: str, starts: datetime, ends: datetime) -> bool:
    """Whether two zones keep the same UTC offset at every moment from `starts` to `ends`: their
    offsets agree twice a day, and wherever either changes, both change at the same minute."""
    zones = (ZoneInfo(first), ZoneInfo(second))
    moment = starts.astimezone(UTC)
    before = tuple(moment.astimezone(zone).utcoffset() for zone in zones)
    while moment < ends:
        # Never past the end, where the zones may part.
        following = min(moment + _STEP, ends)
        after = tuple(following.astimezone(zone).utcoffset() for zone in zones)
        if after[0] != after[1]:
            return False
        if after != before and len({_change(zone, moment, following) for zone in zones}) > 1:
            return False
        moment, before = following, after
    return True


_STEP = timedelta(hours=12)


def _change(zone: ZoneInfo, after: datetime, before: datetime) -> datetime | None:
    """The minute the zone's offset changes between two moments at most half a day apart; None
    if it does not."""
    if after.astimezone(zone).utcoffset() == before.astimezone(zone).utcoffset():
        return None
    while before - after > timedelta(minutes=1):
        middle = after + (before - after) / 2
        if middle.astimezone(zone).utcoffset() == after.astimezone(zone).utcoffset():
            after = middle
        else:
            before = middle
    return before.replace(second=0, microsecond=0)


@cache
def _offsets(iana: str) -> tuple[timedelta | None, ...]:
    """The zone's UTC offset twice a day for the next years, which daylight saving changes show
    up in; computed once per zone."""
    zone = ZoneInfo(iana)
    start = datetime(datetime.now(UTC).year, 1, 1, tzinfo=UTC)
    return tuple(
        (start + timedelta(hours=12 * step)).astimezone(zone).utcoffset()
        for step in range(EQUIVALENCE_YEARS * 366 * 2)
    )


@cache
def _loadable(name: str) -> bool:
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, IsADirectoryError):
        # Some names are folders of the database, such as "America". No other OSError counts: this
        # answer is cached, and a passing fault would make a real zone read in UTC until a restart.
        return False
    return True
