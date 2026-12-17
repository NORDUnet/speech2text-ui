"""The open card and the editor's selection must always agree.

GlitchTip SPEECH2TEXT-PROD-104: after undo or redo a card was drawn open while
the editor's selection was empty, and its Close button raised AttributeError.
Merging with the previous caption or deleting the open card left the selection
on a caption that was no longer in the list, so the keyboard shortcuts failed.
"""
import json
from types import SimpleNamespace

import pytest

from utils.srt import SRTEditor

RESULT = {
    "segments": [
        {"start": i * 2.0, "end": i * 2.0 + 2.0, "text": f"caption {i}", "speaker": f"SPEAKER_0{i % 2}"}
        for i in range(6)
    ],
    "speaker_count": 2,
    "full_transcription": "",
}


@pytest.fixture
def editor(monkeypatch):
    monkeypatch.setattr("utils.srt.app", SimpleNamespace(storage=SimpleNamespace(user={})))
    monkeypatch.setattr("utils.srt.ui.run_javascript", lambda *a, **kw: None)
    monkeypatch.setattr("utils.srt.ui.notify", lambda *a, **kw: None)
    editor = SRTEditor("selection-test", "txt", "test.mp4")
    editor.parse_txt(json.dumps(RESULT))
    editor.update_words_per_minute = lambda: None
    editor.refresh_display = lambda **kw: None
    editor._update_undo_redo_buttons = lambda: None
    editor.mark_as_changed = lambda: None
    editor.update_beforeunload_state = lambda: None
    return editor


def open_cards(editor):
    return [c.index for c in editor.captions if c.is_selected]


def assert_consistent(editor):
    """At most one card is open, and it is the editor's selection."""
    selected = editor.selected_caption
    if selected is None:
        assert open_cards(editor) == []
    else:
        assert selected in editor.captions
        assert open_cards(editor) == [selected.index]


def close(editor, caption, text=None):
    """What the Close button on the card does."""
    speaker = SimpleNamespace(value=caption.speaker)
    editor.select_caption(caption, speaker, True, new_text=caption.text if text is None else text)


@pytest.mark.parametrize("edit", ["merge_with_next", "merge_with_previous", "remove_caption", "add_caption_after"])
def test_undo_and_redo_leave_no_card_open(editor, edit):
    editor.select_caption(editor.captions[2])
    getattr(editor, edit)(editor.selected_caption)

    editor.undo()
    assert editor.selected_caption is None
    assert_consistent(editor)

    editor.redo()
    assert editor.selected_caption is None
    assert_consistent(editor)


def test_close_after_merge_and_undo_does_not_raise(editor):
    editor.select_caption(editor.captions[2])
    editor.merge_with_next(editor.selected_caption)
    editor.undo()

    close(editor, editor.captions[2])
    assert_consistent(editor)


def test_close_on_a_card_drawn_open_without_selection_closes_it(editor):
    # The state undo used to leave behind: drawn open, nothing selected.
    stuck = editor.captions[2]
    stuck.is_selected = True

    close(editor, stuck, text="edited text")

    assert stuck.is_selected is False
    assert editor.selected_caption is None
    assert stuck.text == "edited text"


def test_close_sets_the_speaker_of_its_own_card(editor):
    caption = editor.captions[2]
    editor.select_caption(caption)
    editor.select_caption(caption, SimpleNamespace(value="Interviewer"), True, new_text=caption.text)

    assert caption.speaker == "Interviewer"
    assert "Interviewer" in editor.speakers
    assert_consistent(editor)


def test_close_after_normal_open_still_closes(editor):
    caption = editor.captions[3]
    editor.select_caption(caption)
    close(editor, caption, text="changed")

    assert editor.selected_caption is None
    assert caption.text == "changed"
    assert_consistent(editor)


def test_merge_with_previous_keeps_the_merged_card_open(editor):
    previous = editor.captions[1]
    editor.select_caption(editor.captions[2])
    editor.merge_with_previous(editor.selected_caption)

    assert editor.selected_caption is previous
    assert previous.text == "Caption 1\nCaption 2"
    assert_consistent(editor)

    # The shortcuts that act on the selection work straight away.
    editor.select_next_caption()
    assert editor.selected_caption is editor.captions[2]
    assert_consistent(editor)


def test_merge_with_previous_of_a_closed_card_changes_no_selection(editor):
    open_card = editor.captions[4]
    editor.select_caption(open_card)
    editor.merge_with_previous(editor.captions[2])

    assert editor.selected_caption is open_card
    assert_consistent(editor)


def test_merge_with_next_keeps_the_card_open(editor):
    caption = editor.captions[2]
    editor.select_caption(caption)
    editor.merge_with_next(caption)

    assert editor.selected_caption is caption
    assert_consistent(editor)


def test_deleting_the_open_card_leaves_nothing_open(editor):
    editor.select_caption(editor.captions[2])
    editor.remove_caption(editor.selected_caption)

    assert editor.selected_caption is None
    assert_consistent(editor)

    # Next caption from nothing selected opens the first card, as before.
    editor.select_next_caption()
    assert editor.selected_caption is editor.captions[0]


def test_deleting_another_card_keeps_the_open_one(editor):
    open_card = editor.captions[4]
    editor.select_caption(open_card)
    editor.remove_caption(editor.captions[1])

    assert editor.selected_caption is open_card
    assert_consistent(editor)
