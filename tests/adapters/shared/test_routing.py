"""Each calendar request reaches the adapter of its account's provider (ADR 0022)."""

from dataclasses import dataclass, field
from typing import cast
from unittest.mock import Mock

import pytest

from calendar_sync.application.sync.account_ports import (
    AccountAccess,
    AccountCalendars,
    CalendarAccess,
    DiscoveredCalendar,
)
from calendar_sync.application.sync.errors import (
    AccountAccessCheckFailed,
    AuthorizationNotConfigured,
    ConnectedAccountNotFound,
    ProviderFailure,
)
from calendar_sync.application.sync.provider_descriptors import (
    ProviderDescriptor,
    ProviderDirectory,
    ProviderGuide,
)
from calendar_sync.application.sync.watch_ports import CalendarWatcher, NoticeReader
from calendar_sync.bootstrap.operations import _notice_readers
from calendar_sync.domain.accounts import ProviderKind
from calendar_sync.domain.model import ConnectedAccountId
from calendar_sync.domain.providers import ProviderFailureKind
from calendar_sync.infrastructure.providers.routing import (
    RoutingAccountCalendars,
    RoutingCalendarProvider,
    RoutingCalendarWatcher,
)
from tests.fake_calendar import FakeCalendars
from tests.helpers import event

PERSONAL = ConnectedAccountId("personal-account")
GUIDE = ProviderGuide(ProviderKind.GOOGLE, "example", "Example", "Example Calendar", {})


@dataclass
class StoredKinds:
    kinds: dict[ConnectedAccountId, ProviderKind]
    lookups: list[ConnectedAccountId] = field(default_factory=list)

    def provider_of(self, account_id: ConnectedAccountId) -> ProviderKind | None:
        self.lookups.append(account_id)
        return self.kinds.get(account_id)


def test_a_request_reaches_the_adapter_of_its_accounts_provider() -> None:
    calendars = FakeCalendars()
    source = calendars.put(event())
    router = RoutingCalendarProvider(
        StoredKinds({PERSONAL: ProviderKind.GOOGLE}), {ProviderKind.GOOGLE: calendars}
    )

    assert router.get_event(source.reference) == source


def test_an_accounts_provider_is_looked_up_once() -> None:
    kinds = StoredKinds({PERSONAL: ProviderKind.GOOGLE})
    router = RoutingCalendarProvider(kinds, {ProviderKind.GOOGLE: FakeCalendars()})

    router.get_event(event().reference)
    router.get_event(event().reference)

    assert kinds.lookups == [PERSONAL]


def test_a_request_for_an_account_that_does_not_exist_fails_like_a_provider() -> None:
    calendars = FakeCalendars()
    kinds = StoredKinds({})
    router = RoutingCalendarProvider(kinds, {ProviderKind.GOOGLE: calendars})

    with pytest.raises(ProviderFailure) as raised:
        router.get_event(event().reference)

    assert raised.value.kind is ProviderFailureKind.PERMANENT
    assert raised.value.account_id == PERSONAL
    assert calendars.reads == []
    # An account that later connects is found: only answers are kept.
    kinds.kinds[PERSONAL] = ProviderKind.GOOGLE
    assert router.get_event(event().reference) is None


def test_a_provider_this_installation_has_not_configured_stops_the_rule() -> None:
    # The provider's descriptor names it, though it offers no adapter.
    router = RoutingCalendarProvider.of(
        StoredKinds({PERSONAL: ProviderKind.GOOGLE}),
        ProviderDirectory((ProviderDescriptor(GUIDE),)),
    )

    with pytest.raises(ProviderFailure) as raised:
        router.get_event(event().reference)

    assert raised.value.kind is ProviderFailureKind.PERMANENT
    assert raised.value.provider is ProviderKind.GOOGLE
    assert str(raised.value) == "Example Calendar is not configured on this installation"
    assert raised.value.summary == "Example Calendar rejected synchronization"


def test_a_provider_this_release_does_not_describe_is_named_neutrally() -> None:
    router = RoutingCalendarProvider(StoredKinds({PERSONAL: ProviderKind.GOOGLE}), {})

    with pytest.raises(ProviderFailure) as raised:
        router.get_event(event().reference)

    assert str(raised.value) == "The calendar provider is not configured on this installation"


def test_routing_reads_each_descriptors_adapters() -> None:
    calendars = FakeCalendars()
    source = calendars.put(event())
    discovery = Mock()
    descriptors = ProviderDirectory(
        (
            ProviderDescriptor(
                GUIDE, calendars=cast(AccountCalendars, discovery), provider=calendars
            ),
        )
    )
    kinds = StoredKinds({PERSONAL: ProviderKind.GOOGLE})

    assert RoutingCalendarProvider.of(kinds, descriptors).get_event(source.reference) == source
    RoutingAccountCalendars.of(kinds, descriptors).calendars(PERSONAL)
    discovery.calendars.assert_called_once_with(PERSONAL)


def test_account_calendars_reach_the_accounts_provider() -> None:
    family = DiscoveredCalendar("family", "Family", access=CalendarAccess.OWNER, primary=True)
    google = Mock()
    google.calendars.return_value = (family,)
    router = RoutingAccountCalendars(
        StoredKinds({PERSONAL: ProviderKind.GOOGLE}),
        {ProviderKind.GOOGLE: cast(AccountCalendars, google)},
    )

    assert router.calendars(PERSONAL) == (family,)
    google.calendars.assert_called_once_with(PERSONAL)


def test_account_calendars_of_an_account_that_does_not_exist_are_not_found() -> None:
    router = RoutingAccountCalendars(StoredKinds({}), {})

    with pytest.raises(ConnectedAccountNotFound):
        router.calendars(PERSONAL)


def test_account_calendars_of_an_unconfigured_provider_are_unavailable() -> None:
    router = RoutingAccountCalendars.of(
        StoredKinds({PERSONAL: ProviderKind.GOOGLE}),
        ProviderDirectory((ProviderDescriptor(GUIDE),)),
    )

    with pytest.raises(AuthorizationNotConfigured) as raised:
        router.verify_access(PERSONAL)

    assert str(raised.value) == "Example Calendar is not configured on this installation"


def test_an_access_check_names_the_provider_that_refused_it() -> None:
    refused = AccountAccessCheckFailed("expired", ProviderFailureKind.AUTHENTICATION)
    outlook = Mock()
    outlook.verify_access.side_effect = refused
    router = RoutingAccountCalendars(
        StoredKinds({PERSONAL: ProviderKind.OUTLOOK}),
        {ProviderKind.OUTLOOK: cast(AccountCalendars, outlook)},
    )

    with pytest.raises(AccountAccessCheckFailed) as raised:
        router.verify_access(PERSONAL)

    assert raised.value.provider is ProviderKind.OUTLOOK
    assert raised.value.kind is ProviderFailureKind.AUTHENTICATION


def test_an_access_check_that_passes_names_no_provider() -> None:
    google = Mock()
    google.verify_access.return_value = AccountAccess(3, 2)
    router = RoutingAccountCalendars(
        StoredKinds({PERSONAL: ProviderKind.GOOGLE}),
        {ProviderKind.GOOGLE: cast(AccountCalendars, google)},
    )

    assert router.verify_access(PERSONAL) == AccountAccess(3, 2)


def test_an_accounts_watcher_is_the_one_of_its_provider() -> None:
    watcher = cast(CalendarWatcher, Mock())
    kinds = StoredKinds({PERSONAL: ProviderKind.GOOGLE})
    router = RoutingCalendarWatcher.of(
        kinds, ProviderDirectory((ProviderDescriptor(GUIDE, watcher=watcher),))
    )

    assert router(PERSONAL) is watcher
    assert router(PERSONAL) is watcher
    assert router.provider_of(PERSONAL) is ProviderKind.GOOGLE
    assert kinds.lookups == [PERSONAL]


def test_an_account_whose_provider_cannot_watch_has_no_watcher() -> None:
    router = RoutingCalendarWatcher.of(
        StoredKinds({PERSONAL: ProviderKind.GOOGLE}),
        ProviderDirectory((ProviderDescriptor(GUIDE),)),
    )

    assert router(PERSONAL) is None


def test_an_account_that_does_not_exist_has_no_watcher() -> None:
    kinds = StoredKinds({})
    router = RoutingCalendarWatcher(kinds, {ProviderKind.GOOGLE: cast(CalendarWatcher, Mock())})

    assert router(PERSONAL) is None
    assert router.provider_of(PERSONAL) is None
    # An account that later connects is found: only answers are kept.
    kinds.kinds[PERSONAL] = ProviderKind.GOOGLE
    assert router(PERSONAL) is not None


def test_notices_reach_only_a_provider_that_reads_them() -> None:
    reader = cast(NoticeReader, Mock())
    reading = ProviderDescriptor(GUIDE, notice_reader=reader)
    silent = ProviderDescriptor(
        ProviderGuide(ProviderKind.OUTLOOK, "other", "Other", "Other Calendar", {})
    )

    readers = _notice_readers(ProviderDirectory((reading, silent)))

    assert readers == {"example": (ProviderKind.GOOGLE, reader)}


def test_a_providers_slug_names_where_its_notices_arrive() -> None:
    directory = ProviderDirectory((ProviderDescriptor(GUIDE),))

    assert directory.slug_of(ProviderKind.GOOGLE) == "example"
    with pytest.raises(LookupError):
        directory.slug_of(ProviderKind.OUTLOOK)
