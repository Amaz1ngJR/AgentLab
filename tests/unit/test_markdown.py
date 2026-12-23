"""终端 markdown 渲染的行为测试。

重点在两处历史上出过问题的地方：
  1. 流式与非流式必须渲染出同样的可见文本 —— 之前是两套实现，分叉过。
  2. 不能产出 SGR 以外的转义(如 OSC 8 超链接)，否则 cli 的 footer 宽度算错。
"""
from app.util import markdown as md
from app.util.text import display_width, strip_ansi


def render(text: str, width: int = 40) -> str:
    return md.render(text, width_fn=lambda: width)


def plain(text: str, width: int = 40) -> str:
    return strip_ansi(render(text, width))


def stream(text: str, width: int = 40, chunk: int = 1) -> str:
    """按 chunk 大小切碎喂进去，模拟任意切分的 provider 增量。"""
    renderer = md.MarkdownRenderer(width_fn=lambda: width)
    pieces = [text[i:i + chunk] for i in range(0, len(text), chunk)]
    return "".join(renderer.feed(p) for p in pieces) + renderer.flush()


# ── 行内 ─────────────────────────────────────────────────────────────────────
def test_bold_italic_strike_are_rendered_not_printed():
    out = plain("**粗** 和 *斜* 和 ~~删~~")
    assert out.strip() == "粗 和 斜 和 删"


def test_bold_requires_matching_delimiters():
    """**a__ 不是一对，不能当粗体吃掉。"""
    assert "__" in plain("**a__")


def test_inline_code_content_is_not_treated_as_markdown():
    """代码里的 ** 是内容，不是粗体标记。"""
    assert "**" in plain("`a ** b`")


def test_link_shows_text_and_url_without_osc_escape():
    out = render("[文档](https://example.com/a)")
    assert "文档" in strip_ansi(out)
    assert "https://example.com/a" in strip_ansi(out)
    # OSC 8 的 \033] 不会被 strip_ansi 剥掉，会把 footer 宽度算错
    assert "\033]" not in out


def test_strip_ansi_removes_everything_the_renderer_emits():
    """渲染器只能产出 SGR 序列，否则宽度计算会带上不可见字符。"""
    out = render("# 标题\n\n**粗** `码` [链接](http://x.y)\n\n> 引用\n")
    assert "\033" not in strip_ansi(out)


# ── 块级 ─────────────────────────────────────────────────────────────────────
def test_heading_marker_is_consumed():
    assert plain("## 复杂度").strip() == "复杂度"


def test_bullets_and_ordered_list():
    assert "•" in plain("- 一项")
    assert plain("3. 第三项").strip().startswith("3.")


def test_blockquote_and_rule():
    assert md.MarkdownRenderer.QUOTE_BAR.strip() in plain("> 注意")
    assert plain("---", width=12).strip() == "─" * 12


def test_code_block_replaces_fence_with_bar_and_language_label():
    out = plain("```python\ndef f():\n    return 1\n```\n")
    assert "```" not in out
    assert "python" in out
    assert "  def f():" in out
    # 缩进必须原样保留，pygments 的 stripall 会吃掉它
    assert "      return 1" in out


def test_code_block_without_language_has_no_label_line():
    out = plain("```\nplain text\n```\n")
    assert "  plain text" in out
    assert out.splitlines()[0].strip() == "plain text"


def test_mermaid_player_flowchart_streaming_and_feedback():
    source = """前文
```mermaid
flowchart TB
    UI["用户操作 / Lua 皮肤"]
    Player["Player<br/>播放控制中心"]
    Demux["DemuxWorker<br/>解复用线程"]
    UI -->|播放命令| Player
    Player -->|启动 / Seek / 停止| Demux
    Demux --> VPQ["视频包队列"]
    Demux --> APQ["音频包队列"]
    VPQ --> VD["视频解码线程"]
    APQ --> AD["音频解码线程"]
    VD --> VFQ["视频帧队列"]
    AD --> AFQ["音频帧队列"]
    VFQ --> GL["GLRenderer<br/>主线程渲染"]
    AFQ --> AO["AudioOutput<br/>音频设备"]
    AO -.->|实际播放时间估算| Sync["AVSync<br/>主时钟"]
    Sync -.->|同步调度| Player
    Player -->|等待 / 显示 / 丢帧| GL
```
**后文**"""
    diagram = plain(source, width=80)
    assert diagram.startswith("前文\n┌") and diagram.endswith("\n后文")
    assert all(label in diagram for label in ("播放控制中心", "视频解码线程", "音频解码线程",
                                              "同步调度", "主时钟", "▼", "┄"))
    assert "flowchart" not in diagram and "<br" not in diagram and "\033" not in diagram
    assert max(map(display_width, diagram.splitlines())) < 80
    for chunk in (1, 7, 29):
        assert strip_ansi(stream(source, width=80, chunk=chunk)) == diagram


def test_mermaid_sequence_and_adjacent_fences():
    source = ("```Mermaid\nsequenceDiagram\nAlice->>Bob: 你好\n```\n"
              "```python\nprint(1)\n```\n```mermaid\ngraph LR; A-->B\n```")
    visible = strip_ansi(stream(source, width=80))
    assert "你好" in visible and "print(1)" in visible
    assert visible.count("►") == 2 and "sequenceDiagram" not in visible
    assert md.render(source, color=False) == source


def test_mermaid_shrinks_labels_again_before_vertical_fallback():
    branches = "\n".join(f"A --> B{i}[one two three four five six seven eight]" for i in range(4))
    diagram = plain(f"```mermaid\ngraph TD\n{branches}\n```", width=44)
    assert "┌" in diagram and diagram.count("eight") == 4
    assert max(map(display_width, diagram.splitlines())) < 44


def test_mermaid_vertical_flow_preserves_branches_merge_cycle_and_wrapping():
    source = """```mermaid
flowchart LR
    A[用户发起 Seek] --> B{选择解码路径}
    B -->|音频| C[音频并行预解码]
    B -->|视频| D[视频并行预解码]
    C --> E[等待音视频全部准备完毕]
    D --> E
    E -.->|重试| A
    style E fill:#bbdefb
```
后文"""
    diagram = plain(source, width=32)
    assert "[1] 用户发起 Seek" in diagram and "▼" in diagram
    assert "音频 [3]" in diagram and "视频 [4]" in diagram
    assert "▶ [5]" in diagram and "┄┄▶ 重试 [1]" in diagram
    assert "flowchart" not in diagram and diagram.endswith("后文")
    for width in (16, 32):
        visible = strip_ansi(stream(source, width=width, chunk=3))
        assert visible == plain(source, width=width)
        assert max(map(display_width, visible.splitlines())) < width
        assert "等待音视频全部准备完毕" in "".join(visible.split())


def test_mermaid_falls_back_to_source_when_invalid_incomplete_or_too_wide():
    for body, closing in [("unknownDiagram\n  hello", "```"),
                          ("flowchart TD\n A-->B", ""),
                          ("flowchart LR\n A-->B-->C-->D", "```")]:
        source = f"```mermaid\n{body}\n{closing}"
        visible = strip_ansi(stream(source, width=8))
        assert visible.count("mermaid") == 1
        for line in body.splitlines():
            assert line in visible


def test_table_columns_align_on_wide_characters():
    out = plain(
        "| 算法 | 复杂度 |\n"
        "|------|--------|\n"
        "| 快排 | O(n log n) |\n"
        "| 归 | O(n) |\n"
    )
    rows = [line for line in out.splitlines() if "│" in line]
    assert len(rows) == 3  # 表头 + 两行数据
    lines = out.strip().splitlines()
    assert lines[0].startswith("┌") and lines[0].endswith("┐")
    assert lines[-1].startswith("└") and lines[-1].endswith("┘")
    assert sum(line.startswith("├") and line.endswith("┤") for line in lines) == 2
    assert all(row.startswith("│") and row.endswith("│") for row in rows)
    assert len({display_width(r) for r in lines}) == 1, lines


def test_table_rows_do_not_leave_blank_lines_while_buffering():
    """缓冲表格行时不能每行留一个空行。"""
    out = plain("正文\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n结束\n")
    assert "\n\n\n" not in out


def test_long_table_cells_wrap_without_breaking_borders_or_style():
    description = "录像完成后登记待报目录。" * 5
    identifier = "refreshHourlyManifests()" * 2
    source = f"| 场景 | 处理 |\n| --- | --- |\n| 联网 | **{description}** `{identifier}` |"
    out = render(source, width=36)
    assert len({display_width(line) for line in out.splitlines()}) == 1
    assert display_width(out.splitlines()[0]) < 36
    visible = strip_ansi(out).splitlines()
    values = "".join(line.split("│")[2].strip() for line in visible[3:-1])
    assert values == description + identifier
    code_lines = [line for line in out.splitlines() if any(ch in strip_ansi(line) for ch in "refreshHourly")]
    assert len(code_lines) > 1 and all(md.CYAN in line for line in code_lines)
    assert strip_ansi(stream(source, width=36, chunk=3)) == strip_ansi(out)


def test_narrow_table_falls_back_to_wrapped_labelled_rows():
    out = plain("| 甲 | 乙 | 丙 |\n| --- | --- | --- |\n| 一 | 二 | 三 |", width=9)
    assert "┌" not in out
    assert out.splitlines() == ["甲: 一", "乙: 二", "丙: 三"]
    assert all(display_width(line) <= 9 for line in out.splitlines())


# ── 流式 ─────────────────────────────────────────────────────────────────────
DOC = """# 标题

- **粗体** 和 `代码`
- [链接](https://example.com)

> 引用

| 列 | 值 |
|----|----|
| 甲 | 1 |

---

```python
def f():
    return 1
```

结尾。"""


def test_streaming_matches_non_streaming_visible_text():
    for chunk in (1, 3, 17):
        assert strip_ansi(stream(DOC, chunk=chunk)) == strip_ansi(render(DOC)), chunk


def test_streaming_preserves_content_exactly_for_plain_prose():
    """纯散文不能因为缓冲丢字或重复 —— footer 重绘曾经把内容打两遍。"""
    text = "Hello, 本地模型!"
    assert strip_ansi(stream(text)).rstrip("\n") == text


def test_streaming_flush_emits_trailing_line_without_newline():
    """模型末尾常常不带换行，flush 必须把它补出来。"""
    renderer = md.MarkdownRenderer(width_fn=lambda: 40)
    fed = renderer.feed("最后一行没有换行")
    assert "最后一行没有换行" in strip_ansi(fed + renderer.flush())


def test_streaming_flush_closes_unterminated_code_block():
    renderer = md.MarkdownRenderer(width_fn=lambda: 40)
    out = renderer.feed("```python\ndef f():\n") + renderer.flush()
    assert "  def f():" in strip_ansi(out)


# ── 降级 ─────────────────────────────────────────────────────────────────────
def test_color_disabled_passes_text_through_untouched():
    renderer = md.MarkdownRenderer(color=False)
    assert renderer.feed("**粗**\n") + renderer.flush() == "**粗**\n"


def test_unknown_language_falls_back_without_raising():
    out = plain("```notalanguage\nsome text\n```\n")
    assert "  some text" in out
