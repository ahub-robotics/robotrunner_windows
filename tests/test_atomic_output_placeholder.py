"""An empty reserved file can be filled without overwrite; content stays protected."""
import pytest

from toolset.system.common import atomic_output


def test_empty_placeholder_is_filled_and_content_protected(tmp_path):
    reserved = tmp_path / "out.csv"
    reserved.write_text("")
    with atomic_output(reserved) as temporary:
        temporary.write_text("a,b\n")
    assert reserved.read_text() == "a,b\n"
    with pytest.raises(FileExistsError):
        with atomic_output(reserved) as temporary:
            temporary.write_text("otro")
    assert reserved.read_text() == "a,b\n"
