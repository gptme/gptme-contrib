"""Tests for telling a new gptme config key apart from other annotated lines."""

from __future__ import annotations

from gptme_review.config_keys import adds_config_key, new_config_keys


def test_new_public_field_in_config_dataclass_is_a_key() -> None:
    patch = (
        "@@ -10,3 +10,4 @@ class ChatConfig:\n"
        " class ChatConfig:\n"
        '     """Chat settings."""\n'
        "     stream: bool = True\n"
        "+    delegate: bool = False\n"
    )
    assert new_config_keys(patch) == ["delegate"]


def test_private_field_is_not_a_key() -> None:
    # gptme/gptme#7155: excluded from reading and writing the config.
    patch = (
        "@@ -10,2 +10,3 @@\n"
        " class ChatConfig:\n"
        "     stream: bool = True\n"
        "+    _saved_tools: tuple[str, ...] = field(default=(), repr=False, compare=False)\n"
    )
    assert not adds_config_key(patch)


def test_parameter_of_a_new_function_is_not_a_key() -> None:
    patch = (
        "@@ -40,0 +41,4 @@\n"
        "+def _resolve(\n"
        '+    value: str, default_tools: "Callable[[], list[ToolSpec]]"\n'
        "+) -> list[str]:\n"
        "+    return []\n"
    )
    assert not adds_config_key(patch)


def test_local_after_a_wrapped_signature_is_not_a_key() -> None:
    function = (
        "@@ -40,0 +41,5 @@\n"
        "+def _resolve(\n"
        "+    value: str,\n"
        "+) -> list[str]:\n"
        "+    entries: list[str] = []\n"
        "+    return entries\n"
    )
    method = (
        "@@ -20,3 +20,7 @@ class UserConfig:\n"
        " class UserConfig:\n"
        "+    def merge(\n"
        "+        self,\n"
        "+    ) -> None:\n"
        "+        entries: list[str] = []\n"
    )
    assert not adds_config_key(function)
    assert not adds_config_key(method)


def test_local_and_docstring_lines_in_a_method_are_not_keys() -> None:
    patch = (
        "@@ -20,3 +20,8 @@ class UserConfig:\n"
        " class UserConfig:\n"
        "     def merge(self, other):\n"
        '+        """Merge two configs.\n'
        "+\n"
        "+        Strict: a plain string would be iterated.\n"
        '+        """\n'
        "+        for name in other:\n"
        "+            entries: list[str] = []\n"
    )
    assert not adds_config_key(patch)


def test_field_after_a_method_in_the_same_class_is_a_key() -> None:
    patch = (
        "@@ -20,4 +20,5 @@\n"
        " class UserConfig:\n"
        "     def merge(self, other):\n"
        "         return other\n"
        "\n"
        "+    enabled: list[str] | None = None\n"
    )
    assert new_config_keys(patch) == ["enabled"]


def test_def_inside_a_docstring_does_not_hide_a_field() -> None:
    # A "def ..." line of docstring prose is not a function around the field.
    patch = (
        "@@ -10,4 +10,5 @@\n"
        " class C:\n"
        '     """Doc.\n'
        " def thing\n"
        '     """\n'
        "+    enabled: bool = False\n"
    )
    assert new_config_keys(patch) == ["enabled"]


def test_line_whose_enclosing_block_is_outside_the_hunk_still_counts() -> None:
    # Fail closed: without the class or def in view, it may be a field.
    patch = "@@ -30,2 +30,3 @@\n     stream: bool = True\n+    watch: bool = False\n"
    assert new_config_keys(patch) == ["watch"]


def test_removed_and_empty_patches_add_nothing() -> None:
    assert not adds_config_key(None)
    assert not adds_config_key("@@ -1,2 +1,1 @@\n class A:\n-    gone: int = 1\n")
