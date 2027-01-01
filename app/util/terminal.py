"""Terminal dimensions shared by inline rendering and prompt_toolkit views."""
import asyncio
import os
import shutil
import sys


def terminal_columns(default: int = 80, *, output=None) -> int:
    """Physical columns, before reserving the right margin."""
    if output is not None:
        # Win32Output (also used by Windows10_Output and ConEmuOutput)
        # excludes the last cell in get_size(). The visible rectangle is inclusive.
        screen_info = getattr(output, "get_win32_screen_buffer_info", None)
        if screen_info is not None:
            window = screen_info().srWindow
            return max(1, window.Right - window.Left + 1)
        return max(1, output.get_size().columns)

    # Prefer a live TTY over a stale COLUMNS exported by the parent shell.
    try:
        columns = os.get_terminal_size(sys.stdout.fileno()).columns
        if columns > 0:
            return columns
    except (AttributeError, OSError, ValueError):
        pass
    try:
        columns = shutil.get_terminal_size((default, 24)).columns
    except (OSError, ValueError):
        return default
    return columns if columns > 0 else default


def usable_columns(columns: int) -> int:
    """Reserve one cell so writing a complete row cannot trigger auto-wrap."""
    return max(1, columns - 1)


def watch_diagram_width(app, active=lambda: True):
    """Cover the interval before prompt_toolkit's first size poll on Windows."""
    async def watch(columns):
        while active() and not app.is_done:
            await asyncio.sleep(.2)
            current = terminal_columns(output=app.output)
            if current != columns:
                columns = current
                app.invalidate()

    def start(application):
        # Sample synchronously before the first render. Each run owns its task
        # and prompt_toolkit cancels it when the prompt or viewer closes.
        if application.is_running and active():
            application.create_background_task(watch(terminal_columns(output=application.output)))

    app.on_reset += start
