from app.services.tasks.project_tools import line_changes


def test_line_changes_count_like_git_numstat() -> None:
    assert line_changes("", "a\nb\n") == {"lines_added": 2, "lines_removed": 0}
    assert line_changes("a\nb\n-- c\n", "a\nB\n++ d\ne\n") == {"lines_added": 3, "lines_removed": 2}
    assert line_changes("same\n", "same\n") == {"lines_added": 0, "lines_removed": 0}
