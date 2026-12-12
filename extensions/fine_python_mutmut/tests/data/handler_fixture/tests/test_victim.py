from app.victim import add, process


def test_add():
    assert add(1, 2) == 3


def test_process():
    assert process([1, 2]) == [2, 4]
