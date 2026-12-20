import pytest

from usefulness import is_vision_request


@pytest.mark.parametrize('text', [
    "what's on my desk", 'mira, what is on my desk', 'whats on the desk', 'what’s in front of me',
    'what am i holding', 'what is in my hand', 'check the print', "how's my print looking",
    'look at this', 'take a look at my desk', 'can you see this', 'what do you see', 'describe my desk',
])
def test_desk_questions_look(text):
    assert is_vision_request(text)


@pytest.mark.parametrize('text', [
    "what's on my calendar", 'what is on my list today', 'look at my email', 'can you see my schedule',
    "what's the weather", 'remind me to look up flights', 'set a timer',
])
def test_other_questions_do_not_look(text):
    assert not is_vision_request(text)
