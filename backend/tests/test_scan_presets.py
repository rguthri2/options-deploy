from app.scan_fields import SCAN_FIELDS_BY_KEY
from app.scan_presets import SCAN_PRESETS, SCAN_PRESETS_BY_KEY

# Fields a preset may sort/filter on beyond the numeric picker's registry -- same allowance
# main.py's filter parsing makes for "sector" (a string, matched by `equals`, not min/max).
_EXTRA_KNOWN_FIELDS = {"sector"}


def test_preset_keys_are_unique_and_indexed():
    keys = [p.key for p in SCAN_PRESETS]
    assert len(keys) == len(set(keys))
    assert set(SCAN_PRESETS_BY_KEY) == set(keys)


def test_all_stocks_preset_has_no_filters():
    assert SCAN_PRESETS_BY_KEY["all"].filters == []


def test_every_preset_field_is_known():
    """Every field a preset filters or sorts by must be something the enriched quote row
    actually carries (the scan-fields registry, or an allowed extra like `sector`) -- otherwise
    the preset would silently match nothing once wired through apply_filters()."""
    known = set(SCAN_FIELDS_BY_KEY) | _EXTRA_KNOWN_FIELDS
    for p in SCAN_PRESETS:
        assert p.sort_field in known, f"{p.key}: unknown sort_field {p.sort_field!r}"
        for f in p.filters:
            assert f.field in known, f"{p.key}: unknown filter field {f.field!r}"


def test_new_high_undervalued_filters_are_sane():
    p = SCAN_PRESETS_BY_KEY["new_high_undervalued"]
    by_field = {f.field: f for f in p.filters}
    assert by_field["pct_from_high_pct"].min is not None and by_field["pct_from_high_pct"].max == 0.0
    assert by_field["pe_ratio"].max is not None


def test_healthy_growth_tech_filters_on_sector():
    p = SCAN_PRESETS_BY_KEY["healthy_growth_tech"]
    sector_filter = next(f for f in p.filters if f.field == "sector")
    assert sector_filter.equals == "Technology"
