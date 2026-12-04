"""TUI plugin interface and action registry."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar

from textual.screen import Screen

if TYPE_CHECKING:
    from sereto.tui.app import SeretoUnifiedApp

type ScreenFactory = Callable[[SeretoUnifiedApp], Screen[Any]] | Callable[[], Screen[Any]]


class TuiPlugin:
    """Interface that every plugin which should be also part of the TUI must implement.

    Subclass this class, set the required class attributes, and register it
    from your plugin module's ``register_tui_actions`` function.  SeReTo calls
    that function during :func:`~sereto.cli.cli.load_plugins` (when plugins are
    enabled in global settings), exactly mirroring how ``register_commands`` is
    used for CLI commands.

    To support ``exit_after_action``, call ``app.finish_action(entry_id, message)``
    after the action succeeds, before dismissing or replacing the launch screen.
    If it returns ``True``, skip the normal UI follow-up: the app is exiting.

    Required class attributes:
        label (str): Text shown on the action-bar button within home page.
        screen (Callable[[SeretoUnifiedApp], Screen]): Factory invoked with the
            running app when the button is pressed (or the entry point is
            reached), and returning the :class:`~textual.screen.Screen` to
            push. A bare zero-arg ``Screen`` subclass also works as long as it
            tolerates the extra call-site argument being ignored (use
            ``staticmethod(lambda app: MyScreen())`` in that case). Plugins
            that need private state should build it inside the factory and
            inject it via launch_tui's ``plugin_context`` parameter.

    Optional class attributes:
        id (str): Unique key used for ``launch_tui(entry_point=…)`` routing.
            Defaults to the lower-cased class name when not set.
        requires_project (bool): When ``True`` (the default) the action is
            blocked if no project is currently selected.
        show_in_bar (bool): When ``True`` (the default) a button is rendered in
            the action bar.  Set to ``False`` for entry-point-only tokens.
        binding (str): Optional key (e.g. ``"a"``) which opens the plugin's screen
            from the project browser; shown in the footer with ``label`` as its
            description.  No key binding is created when not set.
        precursor_id (str): Optional id of another registered plugin/screen which
            should be pushed onto the stack *before* this plugin's screen.  Use
            this when the current plugin's screen requires a parent screen below
            it (e.g. a sub-screen that needs its menu screen under it).

    Plugin module convention::

        # my_plugin/__init__.py
        def register_commands(cli):
            cli.add_command(my_command)        # CLI integration

        def register_tui_actions(register_plugin):
            from my_plugin.tui_plugins import CspPlugin
            register_plugin(CspPlugin)          # TUI integration

    Plugin :class:`TuiPlugin` subclass::

        from sereto.tui import TuiPlugin
        from my_plugin.screens import MyScreen

        class MyPlugin(TuiPlugin):
            label = "Just my plugin"
            screen = staticmethod(lambda app: MyScreen())
            # requires_project = True   # default
            # show_in_bar = True        # default
            # binding = "m"             # key which opens the screen from the project browser
    """

    label: ClassVar[str]
    screen: ClassVar[ScreenFactory]
    id: ClassVar[str | None] = None
    requires_project: ClassVar[bool] = True
    show_in_bar: ClassVar[bool] = True
    precursor_id: ClassVar[str | None] = None
    binding: ClassVar[str | None] = None

    def __init_subclass__(cls, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)
        missing = [a for a in ("label", "screen") if not hasattr(cls, a)]
        if missing:
            raise TypeError(
                f"{cls.__name__} must define the following class attribute(s): " + ", ".join(f"'{a}'" for a in missing)
            )


@dataclass(frozen=True)
class _TuiEntry:
    """Internal record for a registered action."""

    id: str
    label: str
    requires_project: bool
    screen: Callable[[SeretoUnifiedApp], Screen[Any]]
    show_in_bar: bool = field(default=True)
    precursor_id: str | None = field(default=None)
    binding: str | None = field(default=None)


# Module-level registry — populated from built-in TuiPlugin subclasses and
# discovered plugin TuiPlugin subclasses before launch_tui() starts the app.
_ACTION_REGISTRY: list[_TuiEntry] = []


def _register_entry(entry: _TuiEntry) -> None:
    """Add/replace an entry in :data:`_ACTION_REGISTRY` by id."""
    for i, existing in enumerate(_ACTION_REGISTRY):
        if existing.id == entry.id:
            _ACTION_REGISTRY[i] = entry
            return
    _ACTION_REGISTRY.append(entry)


def register_tui_plugin(plugin: type[TuiPlugin]) -> None:
    """Register a :class:`TuiPlugin` subclass in the action registry.

    Call this from your plugin module's ``register_tui_actions`` function::

        def register_tui_actions(register_plugin):
            register_plugin(CspPlugin)

    SeReTo passes this function as the ``register_plugin`` argument when
    loading plugins via :func:`~sereto.cli.cli.load_plugins`.

    Registering the same plugin id again replaces the existing entry
    instead of appending a duplicate.
    """
    entry_id = plugin.id or plugin.__name__.lower()
    _register_entry(
        _TuiEntry(
            entry_id,
            plugin.label,
            plugin.requires_project,
            plugin.screen,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
            plugin.show_in_bar,
            plugin.precursor_id,
            plugin.binding,
        )
    )


def register_tui_alias(entry_id: str, screen: Callable[[SeretoUnifiedApp], Screen[Any]]) -> None:
    """Register an action available by entry point but hidden from the action bar."""
    _register_entry(_TuiEntry(entry_id, "", True, screen, show_in_bar=False))


def list_tui_actions() -> tuple[_TuiEntry, ...]:
    """Return a read-only snapshot of the registered actions in display order."""
    return tuple(_ACTION_REGISTRY)


def get_tui_action_path(entry_id: str) -> tuple[_TuiEntry, ...]:
    """Return the precursors followed by the requested action, or empty if it is not registered."""
    action = next((entry for entry in _ACTION_REGISTRY if entry.id == entry_id), None)
    if action is None:
        return ()
    return (*_precursor_chain(action), action)


def _precursor_chain(action: _TuiEntry, _seen: frozenset[str] = frozenset()) -> list[_TuiEntry]:
    """Return ordered precursor entries for *action*, outermost first."""
    if action.precursor_id is None or action.precursor_id in _seen:
        return []  # no precursor, or cycle guard
    precursor = next((a for a in _ACTION_REGISTRY if a.id == action.precursor_id), None)
    if precursor is None:
        return []
    return [*_precursor_chain(precursor, _seen | {action.id}), precursor]
