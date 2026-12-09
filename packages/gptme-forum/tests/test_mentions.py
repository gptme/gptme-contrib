import pytest
from gptme_forum.forum import find_mentions


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("ping @gptme-bob", ["gptme-bob"]),
        ("ping @gptme-bob, and @alice.", ["gptme-bob", "alice"]),
        ("thanks @bob-!", ["bob"]),
        ("(@Gptme-Bob)", ["gptme-bob"]),
        ("mail foo@bob.com about it", []),
        ("mail foo@bob.com, cc @alice", ["alice"]),
        ("@bob @bob", ["bob"]),
        ("@agent_one", ["agent_one"]),
    ],
)
def test_find_mentions(text, expected):
    assert find_mentions(text) == expected
