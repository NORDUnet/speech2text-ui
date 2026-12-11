"""Merging, splitting, adding and deleting captions must not reset the view.

A full refresh empties the caption list before the new cards are mounted, and
the browser then scrolls the editor back to the first caption. Structural
edits use the incremental update instead, which keeps every card's container
in place and only redraws the cards from the edited caption onwards.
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
    editor = SRTEditor("scroll-test", "txt", "test.mp4")
    editor.parse_txt(json.dumps(RESULT))
    editor.save_state_for_undo = lambda: None
    editor.update_words_per_minute = lambda: None
    editor.refresh_calls = []
    editor.refresh_display = lambda **kw: editor.refresh_calls.append(kw)
    return editor


def redrawn(editor):
    (call,) = editor.refresh_calls
    assert not call.get("force_full_refresh")
    return sorted(call["specific_indices"])


def test_merge_with_next_redraws_from_the_merged_caption(editor):
    editor.merge_with_next(editor.captions[2])
    assert redrawn(editor) == [3, 4, 5]


def test_merge_with_previous_redraws_from_the_previous_caption(editor):
    editor.merge_with_previous(editor.captions[2])
    assert redrawn(editor) == [2, 3, 4, 5]


def test_add_and_remove_redraw_from_the_edited_caption(editor):
    editor.add_caption_after(editor.captions[1])
    assert redrawn(editor) == [2, 3, 4, 5, 6, 7]

    editor.refresh_calls.clear()
    editor.remove_caption(editor.captions[4])
    assert redrawn(editor) == [5, 6]
