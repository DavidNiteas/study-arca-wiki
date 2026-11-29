"""P1.1 骨架占位；施工批次替换为正式测试套。"""


def test_scaffold():
    import arca_wiki

    assert arca_wiki.__version__ == "0.1.0"
    assert "wiki-page/v1" in arca_wiki.SUPPORTED_SCHEMAS
