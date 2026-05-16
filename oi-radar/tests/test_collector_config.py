from collector.main import resolve_symbols


def test_resolve_symbols_handles_full_mode_excludes():
    symbols, full_mode, invalid = resolve_symbols(
        {"collector": {"symbols": ["*"], "symbols_exclude": ["BBBUSDT"]}},
        {"AAAUSDT", "BBBUSDT"},
    )

    assert symbols == ["AAAUSDT"]
    assert full_mode is True
    assert invalid == set()


def test_resolve_symbols_recomputes_specific_symbol_list():
    symbols, full_mode, invalid = resolve_symbols(
        {"collector": {"symbols": ["AAAUSDT", "BADUSDT"], "symbols_exclude": []}},
        {"AAAUSDT", "BBBUSDT"},
    )

    assert symbols == ["AAAUSDT"]
    assert full_mode is False
    assert invalid == {"BADUSDT"}
