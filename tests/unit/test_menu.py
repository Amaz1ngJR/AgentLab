"""离线测试：select_menu 的非 TTY 退化路径。

select_menu 在 TTY 下会弹方向键交互界面,无法在 pytest 里直接测;
但非 TTY 会走 _select_menu_fallback,从 stdin 读数字,可以 mock 测试。
"""
from unittest.mock import patch

from app.util.menu import (
    _select_menu_fallback,
    _wrap_display_line,
    _wrap_display_lines,
    select_menu,
)
from app.util.text import display_width


def test_fallback_returns_choice_value():
    with patch("builtins.input", return_value="2"):
        result = _select_menu_fallback(
            choices=[("a", "VAL_A"), ("b", "VAL_B"), ("c", "VAL_C")],
            header_lines=None,
            title="pick one",
        )
    assert result == "VAL_B"


def test_fallback_invalid_index_returns_none():
    with patch("builtins.input", return_value="9"):
        result = _select_menu_fallback(
            choices=[("a", "VAL_A"), ("b", "VAL_B")],
            header_lines=None,
            title="pick",
        )
    assert result is None


def test_fallback_non_numeric_returns_none():
    with patch("builtins.input", return_value="hello"):
        result = _select_menu_fallback(
            choices=[("a", "VAL_A")],
            header_lines=None,
            title="pick",
        )
    assert result is None


def test_fallback_eof_returns_none():
    with patch("builtins.input", side_effect=EOFError):
        result = _select_menu_fallback(
            choices=[("a", "VAL_A")],
            header_lines=None,
            title="pick",
        )
    assert result is None


def test_select_menu_empty_choices_returns_none():
    """空 choices 列表直接返回 None,不弹 UI。"""
    assert select_menu(choices=[]) is None


def test_wrap_display_line_keeps_every_row_within_terminal_width():
    rows = _wrap_display_line(
        "  export GIT_SSH_COMMAND='ssh -i ~/.ssh/gitlab_deploy' --long-option=value",
        32,
    )

    assert len(rows) > 1
    assert all(display_width(row) <= 32 for row in rows)
    assert rows[1].startswith("    ")


def test_wrap_display_line_counts_chinese_as_double_width():
    rows = _wrap_display_line("  当前命令包含一段很长的中文说明文字", 16)

    assert len(rows) > 1
    assert all(display_width(row) <= 16 for row in rows)


def test_wrap_display_lines_expands_embedded_newlines():
    rows = _wrap_display_lines(["first\nsecond", "third"], 80)

    assert rows == ["first", "second", "third"]


def test_select_menu_routes_to_fallback_when_not_tty():
    """sys.stdout 不是 tty 时走 _select_menu_fallback,不会启动 prompt_toolkit。"""
    with patch("sys.stdout") as mock_stdout, patch("sys.stdin") as mock_stdin, \
         patch("builtins.input", return_value="1"):
        mock_stdout.isatty.return_value = False
        mock_stdin.isatty.return_value = False
        result = select_menu(
            choices=[("yes", True), ("no", False)],
            title="pick",
        )
    assert result is True


def _not_a_tty(mock_stdout, mock_stdin):
    mock_stdout.isatty.return_value = False
    mock_stdin.isatty.return_value = False


def test_cancellable_menu_reads_a_line_without_a_tty_instead_of_running_the_app_loop():
    from app.agent.cancel import CancelToken

    with patch("sys.stdout") as mock_stdout, patch("sys.stdin") as mock_stdin, \
         patch("builtins.input", return_value="2"), \
         patch("app.util.menu.Application", side_effect=AssertionError("app loop needs a TTY")):
        _not_a_tty(mock_stdout, mock_stdin)
        result = select_menu(choices=[("yes", True), ("no", False)], cancel=CancelToken())
    assert result is False


def test_cancelled_token_skips_the_blocking_read_without_a_tty():
    from app.agent.cancel import CancelToken

    cancel = CancelToken()
    cancel.cancel("stopped")
    with patch("sys.stdout") as mock_stdout, patch("sys.stdin") as mock_stdin, \
         patch("builtins.input", side_effect=AssertionError("must not read stdin")):
        _not_a_tty(mock_stdout, mock_stdin)
        assert select_menu(choices=[("yes", True)], cancel=cancel) is None


def test_answer_typed_after_cancellation_is_discarded_without_a_tty():
    from app.agent.cancel import CancelToken

    cancel = CancelToken()

    def answer_after_cancel(prompt):
        cancel.cancel("stopped")
        return "1"

    with patch("sys.stdout") as mock_stdout, patch("sys.stdin") as mock_stdin, \
         patch("builtins.input", side_effect=answer_after_cancel):
        _not_a_tty(mock_stdout, mock_stdin)
        assert select_menu(choices=[("yes", True)], cancel=cancel) is None
