"""Run the full-screen transcript, composer, and interactive turn lifecycle."""
import asyncio
import time
from collections.abc import Callable

from prompt_toolkit.application import Application
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import ANSI
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.input import Input
from prompt_toolkit.input.ansi_escape_sequences import ANSI_SEQUENCES
from prompt_toolkit.key_binding import KeyBindings, merge_key_bindings
from prompt_toolkit.key_binding.defaults import load_key_bindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import (
    ConditionalContainer,
    FormattedTextControl,
    HSplit,
    Layout,
    VSplit,
    Window,
    WindowAlign,
)
from prompt_toolkit.layout.controls import BufferControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.processors import AfterInput, ConditionalProcessor
from prompt_toolkit.mouse_events import MouseEvent, MouseEventType
from prompt_toolkit.output import Output
from prompt_toolkit.styles import Style
from prompt_toolkit.utils import get_cwidth

from ..conversation import Conversation, InvocationError
from ..preferences import PET_NAMES, UserPreferences
from .clipboard import copy_text
from .commands import COMMANDS, command_output, matching_commands, parse_slash_command, reasoning_command
from .history import TranscriptControl
from .pets import PET_FRAME_INTERVAL, PETS, pet_frame, pet_rows, pet_width
from .rendering import BOLD, BOLD_CYAN, DIM, format_elapsed, format_tokens, header_pet_fits, sgr, shimmer
from .session import header_context, session_info
from .terminal import use_color
from .transcript import ReasoningBlock, Transcript

PLACEHOLDER = "Ask the agent anything"
ESCAPE_TIMEOUT = 0.1
FRAME_INTERVAL = 0.08
MOUSE_SCROLL_LINES = 3


class _WheelFallbackWindow(Window):
    """Delegate mouse-wheel events unless this window can scroll its own content."""

    def __init__(
        self, *args, on_wheel: Callable[[int], None], on_mouse_release: Callable[[], None], **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self._on_wheel = on_wheel
        self._on_mouse_release = on_mouse_release

    def _can_scroll_self(self, direction: int) -> bool:
        info = self.render_info
        if info is None or info.content_height <= info.window_height:
            return False
        if direction < 0:
            return self.vertical_scroll > 0
        return info.last_visible_line() < info.content_height - 1

    def _mouse_handler(self, mouse_event: MouseEvent):
        if mouse_event.event_type == MouseEventType.MOUSE_UP:
            self._on_mouse_release()
            return None
        if mouse_event.event_type == MouseEventType.SCROLL_UP:
            if self._can_scroll_self(-1):
                return super()._mouse_handler(mouse_event)
            self._on_wheel(-1)
            return None
        if mouse_event.event_type == MouseEventType.SCROLL_DOWN:
            if self._can_scroll_self(1):
                return super()._mouse_handler(mouse_event)
            self._on_wheel(1)
            return None
        return super()._mouse_handler(mouse_event)


class _ComposerControl(BufferControl):
    """Clear transcript selection on a composer click and finish cross-pane drags."""

    def __init__(self, *args, on_mouse: Callable[[MouseEvent], None], **kwargs):
        super().__init__(*args, **kwargs)
        self._on_mouse = on_mouse

    def mouse_handler(self, mouse_event: MouseEvent):
        self._on_mouse(mouse_event)
        return super().mouse_handler(mouse_event)


class AgentTui:
    """Full-screen terminal UI with a scrollable transcript above the composer."""

    def __init__(
        self,
        conversation: Conversation,
        preferences: UserPreferences,
        *,
        input: Input | None = None,
        output: Output | None = None,
        color: bool | None = None,
    ):
        # prompt-toolkit defines ControlInsert but omits its standard xterm
        # sequence. Preserve any mapping supplied by a future library version.
        ANSI_SEQUENCES.setdefault("\x1b[2;5~", Keys.ControlInsert)
        self.conversation = conversation
        self._header_context = header_context()
        self.color = use_color() if color is None else color
        self.preferences = preferences
        self.pet = preferences.pet()
        self._pet_animations_enabled = preferences.pet_animations_enabled()
        self._pet_animation_task: asyncio.Task[None] | None = None
        self.mouse_scroll_speed = preferences.scroll_speed()
        self._scroll_remainder = 0.0
        self._header_frame = 0
        self._header_frames: dict[int, list[str]] = {}
        self._header_info: dict[str, str | None] = {}
        self._header_started = 0.0
        self._picker_frame = 0
        self._picker_started = 0.0
        self._picker_art_fits = False
        self._header_len = 0
        self._header_width = 0
        self._reasoning_anchor: int | None = None
        self._in_pager = False
        self._pet_picker_index: int | None = None
        self._editing_settings = False
        self._draft_pet_animations = self._pet_animations_enabled
        self._settings_error = ""
        self._copy_status = ""
        self._copy_task: asyncio.Task | None = None
        self._pending_copy: str | None = None
        self._name_buffer = Buffer(multiline=False)
        self._system_prompt_buffer = Buffer(multiline=True)
        self.transcript = Transcript(
            self._emit, self._width, self.color, disclose_reasoning=self._insert_reasoning,
        )
        self._history = TranscriptControl(
            lambda: self.transcript.tail(separate_stream=True),
            on_width_change=self._sync_width,
            on_wheel=self._scroll_wheel,
            focusable=lambda: self._in_pager,
            on_select=self._selection_changed,
            on_toggle_reasoning=self._reasoning_toggled,
        )
        self._history_window = Window(self._history, height=Dimension(min=1), wrap_lines=True)
        self.conversation.observe(self.transcript)
        self.task: asyncio.Task | None = None
        self.turn_started = 0.0
        self.stop_requested = False
        self.buffer = Buffer(
            multiline=True,
            history=InMemoryHistory(),
            on_text_changed=lambda _: self._clear_selection(),
            on_cursor_position_changed=lambda _: self._clear_selection(),
        )
        self.app = Application(
            layout=self._layout(),
            key_bindings=merge_key_bindings([load_key_bindings(), self._bindings()]),
            style=Style.from_dict(
                {
                    "user": "#005f5f" if self.transcript.light else "#afd7d7",
                    "prompt": "bold ansicyan",
                    "placeholder": "ansibrightblack italic",
                }
                if self.color
                else {}
            ),
            full_screen=True,
            mouse_support=Condition(lambda: not self._editing_settings),
            erase_when_done=True,
            input=input,
            output=output,
        )
        self.app.ttimeoutlen = ESCAPE_TIMEOUT

    # Agent and output plumbing

    @property
    def running(self) -> bool:
        return self.task is not None and not self.task.done()

    def _width(self) -> int:
        return self.app.output.get_size().columns

    def _emit(self, lines: list[str]) -> None:
        self._history.rows.extend(lines)
        self.app.invalidate()

    def _insert_reasoning(self, block: ReasoningBlock) -> None:
        anchor = self._reasoning_anchor if self._reasoning_anchor is not None else len(self._history.rows)
        self._history.rows.insert(anchor, block)
        self.app.invalidate()

    # Selection and clipboard

    def _selection_changed(self) -> None:
        self._copy_status = ""
        self.app.current_buffer.exit_selection()
        info = self._history_window.render_info
        if (
            self._history.has_selection
            and self._history.first_line is None
            and info is not None
            and info.content_height > info.window_height
        ):
            # Keep the visible rows in place even when the working indicator
            # disappears or the composer changes height during a selection.
            self._history.first_line = info.first_visible_line()
            self._history_window.vertical_scroll = self._history.first_line

    def _clear_selection(self) -> None:
        self._history.clear_selection()
        self._copy_status = ""

    def _composer_mouse(self, mouse_event: MouseEvent) -> None:
        if mouse_event.event_type == MouseEventType.MOUSE_DOWN:
            self._clear_selection()
        elif mouse_event.event_type == MouseEventType.MOUSE_UP:
            self._history.end_drag()

    def _has_selection(self) -> bool:
        buffer = self.app.current_buffer
        return self._history.has_selection or (
            buffer.selection_state is not None
            and buffer.document.selection_range()[0] != buffer.document.selection_range()[1]
        )

    def _copy_selection(self) -> bool:
        # A newly selected composer/settings range takes precedence over a
        # transcript selection. Reading the document never cuts or clears it.
        buffer = self.app.current_buffer
        text = buffer.document.cut_selection()[1].text if buffer.selection_state is not None else ""
        if not text:
            text = self._history.selected_text()
        if not text:
            return False
        self.app.clipboard.set_text(text)
        self._pending_copy = text
        self._copy_status = "Copying selection…"
        if self._copy_task is None or self._copy_task.done():
            self._copy_task = self.app.create_background_task(self._write_clipboard())
        return True

    async def _write_clipboard(self) -> None:
        # Serialize writes so a slower native clipboard cannot overwrite a
        # newer request. Coalesce repeated requests to the latest selection.
        while self._pending_copy is not None:
            text, self._pending_copy = self._pending_copy, None
            status = await copy_text(text, self.app.output)
            if self._pending_copy is None:
                self._copy_status = status
                # Retain selection for retry, including a newer selection made
                # while awaiting the native clipboard.
                self.app.invalidate()

    # Transcript overlay (Ctrl+T)

    def _open_pager(self) -> None:
        if self._in_pager:
            return
        self._in_pager = True
        self.app.layout.focus(self._history_window)
        self.app.invalidate()

    def _close_pager(self) -> None:
        if not self._in_pager:
            return
        self._in_pager = False
        self._history.focused_reasoning = None
        self._clear_selection()
        self.app.layout.focus(self._composer)
        self.app.invalidate()

    def _toggle_pager(self) -> None:
        if self._in_pager:
            self._close_pager()
        else:
            self._open_pager()

    def _focus_reasoning(self, direction: int) -> None:
        line = self._history.focus_reasoning(direction)
        if line is None:
            return
        info = self._history_window.render_info
        if info is None or line not in info.displayed_lines:
            self._history.first_line = line
            self._history_window.vertical_scroll = line
        self._selection_changed()
        self.app.invalidate()

    def _reasoning_toggled(self, line: int, delta: int) -> None:
        info = self._history_window.render_info
        if (
            self._history.first_line is None
            and info is not None
            and delta > 0
            and line < info.content_height + delta - info.window_height
        ):
            # Keep the disclosure on screen if expanded rows would push it above the live view.
            self._history.first_line = info.first_visible_line()
        if self._history.first_line is not None:
            self._history_window.vertical_scroll = self._history.first_line
        self._selection_changed()
        self.app.invalidate()

    # Pet selection

    def _open_pet_picker(self) -> None:
        self._clear_selection()
        self._pet_picker_index = PET_NAMES.index(self.pet)
        self._reset_picker_animation()
        self.app.layout.focus(self._picker_window)
        self.app.invalidate()

    def _close_pet_picker(self) -> None:
        self._pet_picker_index = None
        self.app.layout.focus(self._composer)
        self.app.invalidate()

    def _move_pet_picker(self, delta: int) -> None:
        if self._pet_picker_index is None:
            return
        self._pet_picker_index = (self._pet_picker_index + delta) % len(PET_NAMES)
        self._reset_picker_animation()
        self.app.invalidate()

    def _reset_picker_animation(self) -> None:
        self._picker_frame = 0
        self._picker_started = time.monotonic()

    def _apply_pet_animations(self, enabled: bool) -> None:
        self._pet_animations_enabled = enabled
        if enabled:
            self._start_pet_animation()
        else:
            if self._pet_animation_task is not None:
                self._pet_animation_task.cancel()
                self._pet_animation_task = None
            self._header_frame = self._picker_frame = 0

    def _select_pet(self, name: str) -> None:
        try:
            canonical = self.preferences.select_pet(name)
        except ValueError as error:
            self.transcript.error(str(error))
            return
        except OSError as error:
            self.transcript.error(f"Could not save pet preference: {error}")
            return
        self._header_frame = 0
        self._header_started = time.monotonic()
        self.pet = canonical
        self._refresh_header()
        self.transcript.info(f"Selected pet: {canonical}.")

    # Settings

    def _open_settings(self) -> None:
        self._clear_selection()
        details = self.conversation.details()
        name, prompt = details.name, details.system_prompt
        self._name_buffer.reset(Document(name, len(name)))
        self._system_prompt_buffer.reset(Document(prompt))
        self._draft_pet_animations = self._pet_animations_enabled
        self._settings_error = ""
        self._editing_settings = True
        self.app.layout.focus(self._name_field)

    def _close_settings(self) -> None:
        self._editing_settings = False
        self.app.layout.focus(self._composer)

    def _save_settings(self) -> None:
        name, prompt = self._name_buffer.text, self._system_prompt_buffer.text
        details = self.conversation.details()
        animations = (
            self._draft_pet_animations if self._draft_pet_animations != self._pet_animations_enabled else None
        )
        try:
            if (name, prompt) != (details.name, details.system_prompt):
                self.conversation.update_preferences(name, prompt, pet_animations=animations)
            elif animations is not None:
                self.preferences.set_pet_animations(animations)
        except ValueError as error:
            self._settings_error = str(error)
            self.app.layout.focus(self._name_field)
            return
        except OSError as error:
            self._settings_error = f"Could not save settings: {error.strerror or error}"
            return
        if animations is not None:
            self._apply_pet_animations(animations)
        self._close_settings()
        self._refresh_header()
        self.transcript.info("Settings saved.")

    def _animation_setting_text(self) -> str:
        marker = "›" if self.app.layout.has_focus(self._animation_field) else " "
        checked = "x" if self._draft_pet_animations else " "
        return f"{marker} [{checked}] Animate pets"

    def _header_rows(self) -> list[str]:
        if self._header_frame not in self._header_frames:
            self._header_frames[self._header_frame] = self.transcript.header_rows(
                self._header_width, pet=self.pet, pet_frame=self._header_frame, **self._header_info,
            )
        return self._header_frames[self._header_frame]

    def _refresh_header(self, width: int | None = None, *, invalidate: bool = True) -> None:
        if self._header_len <= 0 or len(self._history.rows) < self._header_len:
            return
        self._header_width = self._width() if width is None else width
        self._header_info = session_info(self.conversation.details(), self._header_context)
        self._header_frames.clear()
        rows = self._header_rows()
        self._history.rows[: self._header_len] = rows
        if self._reasoning_anchor is not None:
            self._reasoning_anchor += len(rows) - self._header_len
        self._header_len = len(rows)
        if invalidate:
            self.app.invalidate()

    def _sync_width(self, width: int) -> None:
        if width != self._header_width and self._header_len > 0:
            self._refresh_header(width=width, invalidate=False)

    # Layout

    def _layout(self) -> Layout:
        def ansi(lines: list[str]):
            return ANSI("\n".join(lines))

        def line_prefix(line_number: int, wrap_count: int):
            if line_number == 0 and wrap_count == 0:
                return [("class:prompt", "› ")]
            return [("", "  ")]

        def wheel_window(*args, **kwargs) -> Window:
            return _WheelFallbackWindow(
                *args,
                on_wheel=self._handle_surface_wheel,
                on_mouse_release=self._history.end_drag,
                **kwargs,
            )

        in_pager = Condition(lambda: self._in_pager)
        in_picker = ~in_pager & Condition(lambda: self._pet_picker_index is not None)
        in_settings = ~in_pager & Condition(lambda: self._editing_settings)
        in_composer = ~in_pager & ~in_picker & ~in_settings
        has_commands = in_composer & Condition(lambda: bool(matching_commands(self.buffer.text)))
        is_running = Condition(lambda: self.running)
        is_empty = Condition(lambda: not self.buffer.text)

        self._composer = wheel_window(
            _ComposerControl(
                self.buffer,
                on_mouse=self._composer_mouse,
                input_processors=[
                    ConditionalProcessor(AfterInput(PLACEHOLDER, style="class:placeholder"), is_empty)
                ],
            ),
            style="class:user",
            get_line_prefix=line_prefix,
            wrap_lines=True,
            dont_extend_height=True,
            height=Dimension(min=1, max=12),
        )
        self._picker_window = wheel_window(
            FormattedTextControl(lambda: ansi(self._pet_picker_rows()), focusable=True),
            dont_extend_height=True,
        )
        self._name_field = Window(BufferControl(self._name_buffer), height=1)
        self._system_prompt_field = Window(
            BufferControl(self._system_prompt_buffer),
            height=Dimension(min=1, max=12),
            wrap_lines=True,
            dont_extend_height=True,
        )
        self._animation_field = Window(
            FormattedTextControl(self._animation_setting_text, focusable=True), height=1,
        )
        settings = HSplit([
            Window(FormattedTextControl("Agent name"), height=1),
            self._name_field,
            Window(FormattedTextControl("System prompt"), height=1),
            self._system_prompt_field,
            self._animation_field,
            ConditionalContainer(
                Window(FormattedTextControl(lambda: self._settings_error), height=1),
                Condition(lambda: bool(self._settings_error)),
            ),
        ])
        pager_header = VSplit([
            wheel_window(
                FormattedTextControl(lambda: ansi(["  " + sgr("T R A N S C R I P T", BOLD, self.color)])),
                height=1,
            ),
            wheel_window(
                FormattedTextControl(lambda: ansi([self._pager_status()])),
                height=1,
                align=WindowAlign.RIGHT,
            ),
        ])
        footer = VSplit([
            wheel_window(FormattedTextControl(lambda: ansi([self._footer_hints()])), height=1),
            wheel_window(
                FormattedTextControl(lambda: ansi([self._footer_status()])),
                height=1,
                align=WindowAlign.RIGHT,
            ),
        ])
        return Layout(
            HSplit([
                ConditionalContainer(pager_header, in_pager),
                ConditionalContainer(
                    wheel_window(
                        FormattedTextControl(lambda: ansi([sgr("─" * self._width(), DIM, self.color)])),
                        height=1,
                    ),
                    in_pager,
                ),
                self._history_window,
                ConditionalContainer(
                    wheel_window(FormattedTextControl(lambda: ansi([self._status_line()])), height=1),
                    is_running,
                ),
                ConditionalContainer(wheel_window(height=Dimension(preferred=1, max=1)), ~in_pager),
                ConditionalContainer(self._composer, in_composer),
                ConditionalContainer(
                    wheel_window(
                        FormattedTextControl(lambda: ansi(self._command_rows())),
                        dont_extend_height=True,
                    ),
                    has_commands,
                ),
                ConditionalContainer(self._picker_window, in_picker),
                ConditionalContainer(settings, in_settings),
                wheel_window(height=Dimension(preferred=1, max=1)),
                footer,
            ]),
            focused_element=self._composer,
        )

    def _status_line(self) -> str:
        elapsed = format_elapsed(time.monotonic() - self.turn_started)
        action = "esc to close" if self._in_pager else "esc to interrupt"
        return (
            "• "
            + shimmer("Working", time.monotonic(), self.color)
            + sgr(f" ({elapsed} • {action})", DIM, self.color)
        )

    def _pager_status(self) -> str:
        total = self._history.visible_count()
        if not total:
            label = "Empty"
        elif self._history.first_line is None:
            label = "Live" if self.running else "Bottom"
        elif self._history.first_line == 0:
            label = f"Top · 1/{total}"
        else:
            row = min(self._history.first_line + 1, total)
            label = f"Row {row}/{total}"
        return sgr(f"{label}  ", DIM, self.color)

    def _command_description(self, command: str) -> str:
        if command in COMMANDS:
            return COMMANDS[command]
        if command.startswith("/pet "):
            name = command.removeprefix("/pet ")
            pet = PETS.get(name)
            if pet is not None:
                suffix = " (current)" if name == self.pet else ""
                return pet.description + suffix
        return ""

    def _command_rows(self) -> list[str]:
        matches = matching_commands(self.buffer.text)
        if not matches:
            return []
        label_width = max(10, max(len(command) for command in matches) + 2)
        rows = []
        for index, command in enumerate(matches):
            label = command.ljust(label_width)
            description = self._command_description(command)
            if index == 0:
                rows.append("  " + sgr(label, BOLD_CYAN, self.color) + description)
            else:
                rows.append("  " + label + sgr(description, DIM, self.color))
        return rows

    def _pet_picker_rows(self) -> list[str]:
        if self._pet_picker_index is None:
            return []
        selected_name = PET_NAMES[self._pet_picker_index]
        left: list[tuple[str, str]] = [
            ("  Choose a pet", "  " + sgr("Choose a pet", BOLD, self.color)),
            ("", ""),
        ]
        for index, name in enumerate(PET_NAMES):
            pet = PETS[name]
            marker = "› " if index == self._pet_picker_index else "  "
            badge = " (current)" if name == self.pet else ""
            plain = f"  {marker}{pet.label}{badge}"
            if index == self._pet_picker_index:
                styled = "  " + sgr(marker + pet.label, BOLD_CYAN, self.color) + sgr(badge, DIM, self.color)
            else:
                styled = "  " + marker + pet.label + sgr(badge, DIM, self.color)
            left.append((plain, styled))
        description = PETS[selected_name].description
        desc_line = "  " + sgr(description, DIM, self.color)

        col_width = max(get_cwidth(plain) for plain, _ in left) + 4
        self._picker_art_fits = self._width() >= col_width + pet_width(selected_name)
        if not self._picker_art_fits:
            return [styled for _, styled in left] + ["", desc_line]
        art = pet_rows(
            selected_name, self.color, true_color=self.transcript.true_color, frame=self._picker_frame,
        )
        height = max(len(left), len(art))
        left += [("", "")] * (height - len(left))
        top_pad = (height - len(art)) // 2
        art = [""] * top_pad + art + [""] * (height - len(art) - top_pad)
        rows = [
            (styled + " " * (col_width - get_cwidth(plain)) + art_line).rstrip()
            for (plain, styled), art_line in zip(left, art, strict=False)
        ]
        rows.extend(["", desc_line])
        return rows

    def _footer_hints(self) -> str:
        if self._has_selection():
            hints = ["⌃C / Ctrl-Insert copy", "esc clear selection"]
        elif self._in_pager:
            if any(isinstance(row, ReasoningBlock) for row in self._history.rows):
                hints = ["Tab/Shift+Tab focus", "⏎ toggle", "↑/↓ scroll", "PgUp/PgDn page", "q/esc back"]
            else:
                hints = ["drag select", "↑/↓ scroll", "PgUp/PgDn page", "Home/End jump", "q/esc back"]
        elif self._editing_settings:
            hints = ["tab switch field", "⌃S save", "esc cancel"]
            if self.app.layout.has_focus(self._animation_field):
                hints.insert(1, "space toggle")
        elif self._pet_picker_index is not None:
            hints = ["↑/↓ choose", "⏎ select", "esc cancel"]
        elif self.running:
            hints = ["drag select", "esc interrupt", "⌃T transcript", "⌃C interrupt"]
        elif matching_commands(self.buffer.text):
            hints = ["tab complete", "⏎ run"]
        elif self.buffer.text:
            hints = ["⏎ send", "⌥⏎ newline", "⌃C clear"]
        else:
            hints = ["drag select", "⏎ send", "⌥⏎ newline", "/ commands", "⌃T transcript", "⌃C quit"]
        return "  " + sgr("   ".join(hints), DIM, self.color)

    def _footer_status(self) -> str:
        if self._copy_status:
            return sgr(self._copy_status + "  ", DIM, self.color)
        parts = []
        if not self._in_pager and self._history.first_line is not None:
            parts.append("↑ scrolled")
        tokens = self.conversation.total_tokens()
        if tokens:
            parts.append(f"{format_tokens(tokens)} tokens used")
        return sgr(" · ".join(parts) + "  ", DIM, self.color) if parts else ""

    # Input handling

    def _handle_surface_wheel(self, direction: int) -> None:
        if self._pet_picker_index is not None and not self._in_pager:
            self._move_pet_picker(direction)
        else:
            self._scroll_wheel(direction)

    def _scroll_wheel(self, direction: int) -> None:
        if (direction < 0 < self._scroll_remainder) or (direction > 0 > self._scroll_remainder):
            self._scroll_remainder = 0.0
        total = self._scroll_remainder + direction * MOUSE_SCROLL_LINES * self.mouse_scroll_speed
        lines = int(total)
        self._scroll_remainder = total - lines
        if lines:
            self._scroll_lines(lines)

    def _scroll_lines(self, delta: int) -> None:
        info = self._history_window.render_info
        if info is None or not info.displayed_lines or delta == 0:
            return
        first = info.first_visible_line()
        last = info.last_visible_line()
        if delta < 0:
            if first == 0:
                return
            target = max(0, first + delta)
            self._history.first_line = target
            self._history_window.vertical_scroll = target
        elif last + delta >= info.content_height - 1:
            self._history.first_line = None
            self._scroll_remainder = 0.0
        else:
            target = first + delta
            self._history.first_line = target
            self._history_window.vertical_scroll = target
        self.app.invalidate()

    def _scroll_history(self, direction: int) -> None:
        info = self._history_window.render_info
        if info is None or not info.displayed_lines:
            return
        page = max(1, info.last_visible_line() - info.first_visible_line())
        self._scroll_lines(direction * page)

    def _scroll_half_page(self, direction: int) -> None:
        info = self._history_window.render_info
        if info is None or not info.displayed_lines:
            return
        half_page = max(1, (info.last_visible_line() - info.first_visible_line()) // 2)
        self._scroll_lines(direction * half_page)

    def _scroll_to_top(self) -> None:
        info = self._history_window.render_info
        if info is not None and info.content_height <= info.window_height:
            return
        self._history.first_line = 0
        self._history_window.vertical_scroll = 0
        self._scroll_remainder = 0.0
        self.app.invalidate()

    def _scroll_to_bottom(self) -> None:
        self._history.first_line = None
        self._scroll_remainder = 0.0
        self.app.invalidate()

    def _bindings(self) -> KeyBindings:
        bindings = KeyBindings()
        in_pager = Condition(lambda: self._in_pager)
        in_picker = ~in_pager & Condition(lambda: self._pet_picker_index is not None)
        in_settings = ~in_pager & Condition(lambda: self._editing_settings)
        in_name = in_settings & Condition(lambda: self.app.layout.has_focus(self._name_field))
        in_animation = in_settings & Condition(lambda: self.app.layout.has_focus(self._animation_field))
        in_composer = ~in_pager & ~in_picker & ~in_settings

        @bindings.add("c-t", filter=~in_settings & ~in_picker)
        def toggle_pager(event):
            self._toggle_pager()

        @bindings.add(Keys.ScrollUp, filter=~in_settings)
        def wheel_up(event):
            self._handle_surface_wheel(-1)

        @bindings.add(Keys.ScrollDown, filter=~in_settings)
        def wheel_down(event):
            self._handle_surface_wheel(1)

        @bindings.add("pageup", filter=~in_settings)
        def page_up(event):
            self._scroll_history(-1)

        @bindings.add("pagedown", filter=~in_settings)
        def page_down(event):
            self._scroll_history(1)

        @bindings.add("c-home", filter=~in_settings)
        def transcript_top(event):
            self._scroll_to_top()

        @bindings.add("c-end", filter=~in_settings)
        def transcript_bottom(event):
            self._scroll_to_bottom()

        @bindings.add("up", filter=in_pager)
        @bindings.add("k", filter=in_pager)
        @bindings.add("c-p", filter=in_pager)
        @bindings.add("c-y", filter=in_pager)
        def pager_up(event):
            self._scroll_lines(-1)

        @bindings.add("down", filter=in_pager)
        @bindings.add("j", filter=in_pager)
        @bindings.add("c-n", filter=in_pager)
        @bindings.add("c-e", filter=in_pager)
        def pager_down(event):
            self._scroll_lines(1)

        @bindings.add("tab", filter=in_pager)
        def pager_focus_next(event):
            self._focus_reasoning(1)

        @bindings.add("s-tab", filter=in_pager)
        def pager_focus_previous(event):
            self._focus_reasoning(-1)

        @bindings.add("enter", filter=in_pager)
        def pager_enter(event):
            if self._history.focused_reasoning is None:
                self._scroll_lines(1)
            else:
                self._history.toggle_focused_reasoning()

        @bindings.add("b", filter=in_pager)
        def pager_page_up(event):
            self._scroll_history(-1)

        @bindings.add(" ", filter=in_pager)
        def pager_page_down(event):
            self._scroll_history(1)

        @bindings.add("c-u", filter=in_pager)
        def pager_half_up(event):
            self._scroll_half_page(-1)

        @bindings.add("c-d", filter=in_pager)
        def pager_half_down(event):
            self._scroll_half_page(1)

        @bindings.add("home", filter=in_pager)
        @bindings.add("g", filter=in_pager)
        @bindings.add("<", filter=in_pager)
        def pager_top(event):
            self._scroll_to_top()

        @bindings.add("end", filter=in_pager)
        @bindings.add("G", filter=in_pager)
        @bindings.add(">", filter=in_pager)
        def pager_bottom(event):
            self._scroll_to_bottom()

        @bindings.add("q", filter=in_pager)
        @bindings.add("escape", eager=True, filter=in_pager)
        def pager_close(event):
            self._close_pager()

        @bindings.add("tab", filter=in_settings)
        @bindings.add("s-tab", filter=in_settings)
        def switch_field(event):
            fields = (self._name_field, self._system_prompt_field, self._animation_field)
            index = fields.index(self.app.layout.current_window)
            step = -1 if event.key_sequence[-1].key == Keys.BackTab else 1
            self.app.layout.focus(fields[(index + step) % len(fields)])

        @bindings.add("enter", filter=in_name)
        def focus_system_prompt(event):
            self.app.layout.focus(self._system_prompt_field)

        @bindings.add(" ", filter=in_animation)
        @bindings.add("enter", filter=in_animation)
        def toggle_animation_setting(event):
            self._draft_pet_animations = not self._draft_pet_animations

        @bindings.add("c-s", filter=in_settings)
        def save_settings_editor(event):
            self._save_settings()

        @bindings.add("escape", eager=True, filter=in_settings)
        def cancel_settings_editor(event):
            self._close_settings()

        @bindings.add("up", filter=in_picker)
        @bindings.add("left", filter=in_picker)
        @bindings.add("k", filter=in_picker)
        def picker_prev(event):
            self._move_pet_picker(-1)

        @bindings.add("down", filter=in_picker)
        @bindings.add("right", filter=in_picker)
        @bindings.add("j", filter=in_picker)
        @bindings.add("tab", filter=in_picker)
        def picker_next(event):
            self._move_pet_picker(1)

        @bindings.add("enter", filter=in_picker)
        def picker_select(event):
            index = self._pet_picker_index
            self._close_pet_picker()
            if index is not None:
                self._select_pet(PET_NAMES[index])

        @bindings.add("escape", eager=True, filter=in_picker)
        def picker_cancel(event):
            self._close_pet_picker()

        @bindings.add("enter", filter=in_composer)
        def submit(event):
            self.submit()

        @bindings.add("escape", "enter", filter=in_composer)
        @bindings.add("c-j", filter=in_composer)
        def newline(event):
            self.buffer.insert_text("\n")

        @bindings.add("tab", filter=in_composer)
        def complete(event):
            matches = matching_commands(self.buffer.text)
            if matches:
                self.buffer.text = matches[0]
                self.buffer.cursor_position = len(self.buffer.text)

        # Eager so Esc interrupts at once instead of waiting to see whether it
        # starts a key sequence; only while running outside overlays, so Alt+Enter works when idle.
        @bindings.add("escape", eager=True, filter=in_composer & Condition(lambda: self.running))
        def escape(event):
            self.interrupt()

        @bindings.add("c-c")
        def control_c(event):
            if self._copy_selection():
                return
            if self._in_pager:
                self._close_pager()
            elif self._editing_settings:
                self._close_settings()
            elif self._pet_picker_index is not None:
                self._close_pet_picker()
            elif self.running:
                self.interrupt()
            elif self.buffer.text:
                self.buffer.reset()
            else:
                self.app.exit()

        @bindings.add("c-insert", filter=Condition(self._has_selection))
        def copy_selection(event):
            self._copy_selection()

        @bindings.add("escape", eager=True, filter=Condition(self._has_selection))
        def clear_selection(event):
            self._clear_selection()
            self.app.current_buffer.exit_selection()

        @bindings.add("c-d", filter=in_composer)
        def control_d(event):
            if not self.buffer.text and not self.running:
                self.app.exit()
            else:
                self.buffer.delete()

        return bindings

    def submit(self) -> None:
        if self.running:
            return
        entered = self.buffer.text
        prompt = entered.strip()
        if not prompt:
            return
        self.buffer.append_to_history()
        self.buffer.reset()
        self._scroll_to_bottom()
        cmd = parse_slash_command(prompt, interactive=True)
        if cmd is not None:
            if cmd.error:
                self.transcript.error(cmd.error)
            elif cmd.name == "/exit":
                self.app.exit()
            elif cmd.name == "/clear":
                try:
                    self.conversation.reset()
                except InvocationError as error:
                    self.transcript.error(str(error))
                    return
                del self._history.rows[self._header_len :]
                self._history.focused_reasoning = None
                self._refresh_header()
                self.transcript.info("Started a new conversation.")
            elif cmd.name == "/reasoning":
                self.transcript.info(reasoning_command(cmd, self.conversation))
            elif cmd.name == "/settings":
                self._open_settings()
            elif cmd.name == "/pet":
                if cmd.arg is None:
                    self._open_pet_picker()
                else:
                    self._select_pet(cmd.arg)
            elif result := command_output(cmd.name, self.conversation):
                self.transcript.info(result)
            return
        self.transcript.user(entered)
        self._reasoning_anchor = len(self._history.rows)
        self.turn_started = time.monotonic()
        self.stop_requested = False
        self.task = self.app.create_background_task(self._respond(prompt))
        self.app.create_background_task(self._animate())

    def interrupt(self) -> None:
        if self.running:
            self.stop_requested = True
            self.task.cancel()

    async def _respond(self, prompt: str) -> None:
        stopped = False
        try:
            await self.conversation.invoke_async(prompt)
        except asyncio.CancelledError:
            if not self.stop_requested:
                raise
            stopped = True
        except InvocationError as error:
            self.transcript.error(str(error))
        finally:
            self.transcript.end_turn(time.monotonic() - self.turn_started, stopped)
            self._reasoning_anchor = None
            self.app.invalidate()

    async def _animate(self) -> None:
        while self.running:
            self.app.invalidate()
            await asyncio.sleep(FRAME_INTERVAL)

    def _start_pet_animation(self) -> None:
        self._header_started = time.monotonic()
        self._reset_picker_animation()
        self._pet_animation_task = self.app.create_background_task(self._animate_pets())

    async def _animate_pets(self) -> None:
        while True:
            await asyncio.sleep(PET_FRAME_INTERVAL)
            now = time.monotonic()
            changed = False
            info = self._history_window.render_info
            if (
                info is not None
                and info.visible_line_to_row_col
                and info.first_visible_line() < self._header_len
                and header_pet_fits(self._header_width, self.pet)
                and not self._history.selecting
            ):
                frame = pet_frame(now - self._header_started, pet=self.pet)
                if self._header_frame != frame:
                    self._header_frame = frame
                    self._history.rows[: self._header_len] = self._header_rows()
                    changed = True
            if self._pet_picker_index is not None and not self._in_pager and self._picker_art_fits:
                preview = PET_NAMES[self._pet_picker_index]
                frame = pet_frame(now - self._picker_started, pet=preview)
                if self._picker_frame != frame:
                    self._picker_frame = frame
                    changed = True
            if changed:
                self.app.invalidate()

    # Entry points

    def _header(self) -> None:
        self._header_width = self._width()
        self._header_info = session_info(self.conversation.details(), self._header_context)
        self._header_frames.clear()
        rows = self._header_rows()
        self._header_len = len(rows)
        self._emit(rows)

    async def run_async(self) -> None:
        def start() -> None:
            self._header_frame = 0
            self._header()
            if self._pet_animations_enabled:
                self._start_pet_animation()

        await self.app.run_async(pre_run=start)

    def run(self) -> None:
        asyncio.run(self.run_async())
