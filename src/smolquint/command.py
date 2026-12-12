# Copyright 2026 Steven Cutting
"""Shared command-scope context and cancellation error for the CLI AnyIO boundary."""

import contextlib
import signal
from collections.abc import Awaitable, Callable, Iterator

import anyio

HANDLED_SIGNALS: tuple[signal.Signals, ...] = (
    signal.SIGINT,
    signal.SIGTERM,
    signal.SIGHUP,
)


class CommandCancelledError(BaseException):
    """Raised by the command boundary when a handled OS signal cancels the command scope."""

    def __init__(
        self,
        sig: signal.Signals,
        *,
        command_label: str,
        check_id: str | None = None,
    ) -> None:
        """Record the signal, command label, and optional active check identifier."""
        self.sig = sig
        self.signal_name = sig.name
        self.command_label = command_label
        self.check_id = check_id
        if check_id is not None:
            message = f"{command_label} interrupted by {sig.name} during {check_id}."
        else:
            message = f"{command_label} interrupted by {sig.name}."
        super().__init__(message)


class CommandContext:
    """Per-command state shared between the CLI signal-receiver task and the command body."""

    def __init__(
        self,
        *,
        signal_drainer: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """Initialize an empty command context with an optional signal-draining hook."""
        self._active_check_id: str | None = None
        self._signal_forwarder: Callable[[signal.Signals], None] | None = None
        self._signal_drainer = signal_drainer
        self._post_exit_signal: signal.Signals | None = None

    @property
    def active_check_id(self) -> str | None:
        """Return the identifier of the check currently executing, if any."""
        return self._active_check_id

    @property
    def post_exit_signal(self) -> signal.Signals | None:
        """Return the first signal absorbed by a post-exit passthrough forwarder, if any."""
        return self._post_exit_signal

    def record_post_exit_signal(self, sig: signal.Signals) -> None:
        """Record the first signal absorbed after a passthrough child exits."""
        if self._post_exit_signal is None:
            self._post_exit_signal = sig

    @contextlib.contextmanager
    def check_context(self, check_id: str) -> Iterator[None]:
        """Record `check_id` as active so a cancelling signal names the interrupted check."""
        previous = self._active_check_id
        self._active_check_id = check_id
        try:
            yield
        finally:
            self._active_check_id = previous

    def set_signal_forwarder(
        self,
        forwarder: Callable[[signal.Signals], None] | None,
    ) -> Callable[[signal.Signals], None] | None:
        """Install `forwarder` on this command context and return the previous one."""
        previous = self._signal_forwarder
        self._signal_forwarder = forwarder
        return previous

    @contextlib.contextmanager
    def forward_signals_to(
        self,
        forwarder: Callable[[signal.Signals], None],
    ) -> Iterator[None]:
        """Forward handled OS signals to `forwarder` instead of cancelling the command scope."""
        previous = self.set_signal_forwarder(forwarder)
        try:
            yield
        finally:
            self.set_signal_forwarder(previous)

    def forward_signal(self, sig: signal.Signals) -> bool:
        """Dispatch `sig` to the active forwarder if installed; return True if forwarded."""
        forwarder = self._signal_forwarder
        if forwarder is None:
            return False
        forwarder(sig)
        return True

    async def settle_signals(self) -> None:
        """Drain pending signal deliveries, then run one unshielded cancellation checkpoint.

        Call before any irreversible synchronous step (such as report rendering or receipt writes)
        so a signal delivered during preceding synchronous code cancels the command scope first.
        """
        if self._signal_drainer is not None:
            await self._signal_drainer()
        await anyio.sleep(0)  # noqa: ASYNC115  anyio.lowlevel is forbidden (decision 0024).
