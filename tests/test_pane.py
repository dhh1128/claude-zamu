"""Visible pane excerpts, including a cropped capture from this worker's Codex pane."""

from pathlib import Path

from zamu import pane


FIXTURES = Path(__file__).parent / "fixtures"


def test_claude_trust_dialog_matches_a_live_visible_capture():
    capture = (FIXTURES / "claude_trust_pane.txt").read_text()
    assert pane.trust_dialog(capture)
    assert pane.trust_dialog("\n".join(capture.splitlines()[-15:]))
    assert pane.trust_dialog("\n".join(capture.splitlines()[-5:]))
    assert pane.trust_dialog(" ❯ No, exit\n   Yes, I trust\n   this folder\n"
                             " Enter to\n confirm · Esc to cancel\n")
    assert not pane.trust_dialog("The worker explained how to trust this folder.\n❯ ")
    assert not pane.trust_dialog("Accessing workspace:\nYes, I trust this folder\n❯ ")
    assert not pane.trust_dialog("Yes, I trust this folder\n❯ Ready\n")


def test_claude_trust_dialog_matches_2_1_354_lowercase_confirmation():
    capture = (FIXTURES / "claude_trust_pane_2_1_354.txt").read_text()
    assert pane.trust_dialog(capture)
    assert pane.trust_dialog("\n".join(capture.rstrip().splitlines()[-5:]))


def test_claude_completion_verbs_are_status_not_worker_words():
    for verb in ("Churned", "Cogitated", "Brewed", "Worked"):
        capture = ("I'm continuing with the acceptance tests.\n"
                   f"✻ {verb} for 2m 13s\n❯ \n")
        assert pane.last_visible_line(capture) == "I'm continuing with the acceptance tests."


def test_historical_claude_prompt_does_not_hide_later_worker_output():
    capture = "❯ Run the acceptance tests\nI'm continuing with the acceptance tests.\n"
    assert pane.last_visible_line(capture) == "I'm continuing with the acceptance tests."


def test_real_codex_visible_capture_quotes_assistant_words():
    capture = (FIXTURES / "codex_pane.txt").read_text()
    assert pane.last_visible_line(capture) == \
        "that historical prompts preserve output below them."


def test_codex_single_line_reply_loses_bullet_chrome():
    capture = ("• I will check the failing tests.\n"
               "• Working (11s • esc to interrupt)\n"
               "› Ask Codex to do anything\n"
               "GPT-6-Sol high · ~/code/repo · Read brief\n"
               "? for shortcuts\n")
    assert pane.last_visible_line(capture) == "I will check the failing tests."


def test_codex_chrome_only_has_no_quote():
    capture = ("• Working (11s • esc to interrupt)\n"
               "› Ask Codex to do anything\n"
               "GPT-6-Sol high · ~/code/repo · Read brief\n"
               "? for shortcuts\n")
    assert pane.last_visible_line(capture) is None


def test_wrapped_unsent_codex_input_is_labelled_as_unsent():
    capture = (FIXTURES / "codex_unsent_pane.txt").read_text()
    assert pane.last_visible_line(capture) == \
        '(unsent input: "zamu-prj: Please review the first result and check whether…")'


def test_queued_codex_message_and_tool_result_are_chrome():
    capture = (FIXTURES / "codex_queued_pane.txt").read_text()
    assert pane.last_visible_line(capture) == "I finished checking the parser tests."


def test_wrapped_codex_tool_output_is_chrome():
    capture = ("• I finished checking the parser tests.\n"
               "• Ran git status --short\n"
               "  └ first output line\n"
               "    another output line\n"
               "    + 52 lines (^t to expand)\n"
               "› Ask Codex to do anything\n"
               "GPT-6-Sol high · ~/code/repo · Read brief\n")
    assert pane.last_visible_line(capture) == "I finished checking the parser tests."


def test_wrapped_unsent_claude_input_is_labelled_as_unsent():
    capture = ("Worker update is complete.\n"
               "❯ Please check the updated branch and\n"
               "  tell me when I can land it.\n")
    assert pane.last_visible_line(capture) == \
        '(unsent input: "Please check the updated branch and tell me when I can land…")'


def test_historical_wrapped_prompt_is_not_worker_output():
    capture = (FIXTURES / "codex_historical_prompt_pane.txt").read_text()
    assert pane.last_visible_line(capture) is None


def test_wrapped_run_header_is_not_worker_output():
    capture = (FIXTURES / "codex_wrapped_run_pane.txt").read_text()
    assert pane.last_visible_line(capture) == "I am checking the acceptance tests."


def test_unsent_preview_keeps_long_path_and_closing_delimiters():
    capture = ("› Check /Users/daniel/code/me/claude-zamu/.worktrees/quiet-quote/zamu/engine.py\n"
               "GPT-6-Sol high · ~/code/repo · Read brief\n")
    quote = pane.last_visible_line(capture)
    assert quote is not None and quote.startswith('(unsent input: "Check /Users/')
    assert len(quote) <= 80 and quote.endswith('…")')


def test_unsent_preview_with_quotes_fits_render_limit():
    capture = '› ' + '"long-token"' * 10 + '\nGPT-6-Sol high · ~/code/repo · Read brief\n'
    quote = pane.last_visible_line(capture)
    assert quote is not None and len(quote) <= 80
    assert quote.startswith('(unsent input: "') and quote.endswith('…")')


def test_dim_claude_suggestion_is_not_unsent_input():
    capture = ("● Waiting for the shell.\n"
               "❯\xa0\x1b[2mis it done yet?\x1b[0m\n")
    assert pane.last_visible_line(capture) == "● Waiting for the shell."


def test_typed_input_before_dim_suggestion_is_still_unsent():
    capture = "❯\xa0typed words \x1b[2mautocomplete\x1b[0m\n"
    assert pane.last_visible_line(capture) == '(unsent input: "typed words")'


def test_dim_styled_prompt_glyph_does_not_hide_typed_input():
    capture = "\x1b[1;2m› \x1b[0mtyped words\n"
    assert pane.last_visible_line(capture) == '(unsent input: "typed words")'
    assert pane.tail(capture) == ["› typed words"]


def test_real_claude_background_shell_footer_is_working():
    capture = (FIXTURES / "claude_background_shell_pane.txt").read_text()
    assert pane.background_shells_running(capture)
    assert pane.last_visible_line(capture) == '(unsent input: "is it done yet?")'
    assert pane.tail(capture) == capture.splitlines()
    assert not pane.background_shells_running("✻ Brewed for 3s · 1 shell still running\n❯\xa0\n")


def test_codex_dim_prompt_continuation_is_not_unsent_input():
    capture = ("• I finished the check.\n"
               "› \n"
               "  \x1b[2msuggested continuation\x1b[0m\n"
               "GPT-6-Sol high · ~/code/repo · Read brief\n")
    assert pane.last_visible_line(capture) == "I finished the check."
