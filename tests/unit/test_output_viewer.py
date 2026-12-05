from types import SimpleNamespace

from prompt_toolkit import PromptSession
from prompt_toolkit.application.current import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.output import DummyOutput


def test_repl_opens_tool_output_with_ctrl_o_and_keeps_draft(monkeypatch, tmp_path):
    from app import cli
    from app.tools.output_archive import archive_output, output_reference
    from app.util import output_viewer

    monkeypatch.setenv("AGENTLAB_OUTPUT_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(cli, "AttachmentStore", lambda: SimpleNamespace())
    monkeypatch.setattr(cli, "_clipboard_key_bindings", lambda *args: KeyBindings())
    monkeypatch.setattr(cli, "_print_stats", lambda session: None)
    archive = archive_output("archived first\n" + "detail\n" * 499 + "archived last\n")
    viewer_frames = []
    viewer_headings = []
    viewer_keys = iter(["\x1b[D", "\x1b[C", "n", "p", "\x0f"])
    prompts = []

    def record(app):
        if app.is_done:
            return
        viewer_frames.append(app.current_buffer.text)
        screen = app.renderer.last_rendered_screen
        viewer_headings.append("".join(screen.data_buffer[0][x].char for x in range(20)))
        pipe.send_text(next(viewer_keys, "\x0f"))

    class Viewer(output_viewer.Application):
        def __init__(self, **kwargs):
            super().__init__(after_render=record, **kwargs)

    def chat(session, submitted, *, live_input, **kwargs):
        prompts.append(submitted)
        with monkeypatch.context() as patch:
            patch.setattr(cli, "_LIVE_INPUT", live_input)
            for name, result in [
                ("plain", "1\n2\n3\n4\nhidden fifth line"),
                ("archive", "preview\n" + output_reference(archive)),
            ]:
                cli._print_tool_result(SimpleNamespace(
                    tool_name="read_file", tool_input={"path": name}, tool_output=result,
                    tool_error=False, elapsed_seconds=0.1,
                ))
        if len(prompts) == 1:
            pipe.send_text("draft\x0f")
        else:
            pipe.send_text("exit\r")
        return "done"

    monkeypatch.setattr(output_viewer, "Application", Viewer)
    monkeypatch.setattr(cli, "_chat_with_cancel", chat)
    router = SimpleNamespace(
        current=SimpleNamespace(auto_execute_enabled=False, messages=[]),
        current_id="sample",
        current_thread_summary=lambda: {"thread_id": "sample", "title": "test"},
    )
    terminal_writes = []

    class RecordingOutput(DummyOutput):
        def write_raw(self, data):
            terminal_writes.append(data)

    output = RecordingOutput()
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        def make_prompt(**kwargs):
            prompt = PromptSession(input=pipe, output=output, **kwargs)
            submitted = False

            def submit_draft(app):
                nonlocal submitted
                if not app.is_done and len(viewer_frames) == 5 and not submitted:
                    submitted = True
                    pipe.send_text(" remains\r")

            prompt.app.after_render += submit_draft
            return prompt

        monkeypatch.setattr(cli, "PromptSession", make_prompt)
        pipe.send_text("run\r")
        assert cli._repl(router) == 0

    assert viewer_frames[0].startswith("archived first")
    assert "hidden fifth line" in viewer_frames[1]
    assert viewer_frames[2] == viewer_frames[0]
    assert viewer_frames[3] != viewer_frames[2]
    assert viewer_frames[4] == viewer_frames[0]
    assert viewer_headings[0].startswith("#2 · 2/2")
    assert viewer_headings[1].startswith("#1 · 1/2")
    log = "".join(terminal_writes)
    assert "#1 Read(plain)" in log
    assert "#2 Read(archive)" in log
    assert prompts == ["run", "draft remains"]
