import json
import math

import pytest

from richletsgo.research.d109.etf import Bar, check, compare, in_range, parse_cnbc, parse_yahoo

SESSIONS = ["2004-01-02", "2004-01-05", "2004-01-06"]


def bar(day: str, o: object = 10.0, h: object = 11.0, lo: object = 9.0, c: object = 10.5) -> Bar:
    return Bar(day, o, h, lo, c)


def test_clean_series_passes() -> None:
    result = check([bar(d) for d in SESSIONS], SESSIONS)
    assert result.ok and result.rejections == [] and result.missing == []


def test_duplicate_rejected_even_with_same_values() -> None:
    bars = [bar(SESSIONS[0]), bar(SESSIONS[0]), bar(SESSIONS[1]), bar(SESSIONS[2])]
    assert check(bars, SESSIONS).rejections == ["2004-01-02 duplicate"]


def test_non_session_rejected() -> None:
    bars = [bar(d) for d in SESSIONS] + [bar("2004-01-03")]
    assert check(bars, SESSIONS).rejections == ["2004-01-03 not an XNYS session in range"]


@pytest.mark.parametrize("value", [0.0, -1.0, None, "x", math.nan, math.inf, True])
def test_bad_values_rejected(value: object) -> None:
    bars = [bar(SESSIONS[0], c=value), bar(SESSIONS[1]), bar(SESSIONS[2])]
    assert check(bars, SESSIONS).rejections == ["2004-01-02 non-numeric or non-positive value"]


@pytest.mark.parametrize(
    ("o", "h", "lo", "c"),
    [
        (10.0, 11.0, 10.2, 10.1),  # low above min(open, close)
        (10.0, 10.4, 9.0, 10.5),  # high below max(open, close)
        (10.0, 9.0, 9.5, 10.0),  # low above high
    ],
)
def test_inconsistent_ohlc_rejected(o: float, h: float, lo: float, c: float) -> None:
    bars = [bar(SESSIONS[0], o, h, lo, c), bar(SESSIONS[1]), bar(SESSIONS[2])]
    assert check(bars, SESSIONS).rejections == ["2004-01-02 inconsistent OHLC"]


def test_ohlc_equal_bounds_accepted() -> None:
    bars = [bar(SESSIONS[0], 10.0, 10.0, 10.0, 10.0), bar(SESSIONS[1]), bar(SESSIONS[2])]
    assert check(bars, SESSIONS).ok


def test_missing_session_is_not_a_rejection() -> None:
    result = check([bar(SESSIONS[0]), bar(SESSIONS[2])], SESSIONS)
    assert result.rejections == [] and result.missing == ["2004-01-05"] and not result.ok


def test_compare_uses_primary_denominator() -> None:
    # 100 vs 101.01: 1.01% with the primary as denominator, 0.99..% the other way.
    diff = compare([bar("d", c=100.0)], [bar("d", c=101.01)])
    assert diff.over == ["d"] and diff.max_day == "d"
    assert compare([bar("d", c=101.01)], [bar("d", c=100.0)]).over == []


def test_compare_exactly_one_percent_passes() -> None:
    assert compare([bar("d", c=100.0)], [bar("d", c=101.0)]).over == []


def test_compare_reports_one_sided_days() -> None:
    diff = compare([bar("a"), bar("b")], [bar("b"), bar("c")])
    assert (diff.compared, diff.only_primary, diff.only_secondary) == (1, ["a"], ["c"])


def test_in_range_is_inclusive() -> None:
    days = ["2003-12-31", "2004-01-02", "2026-10-30", "2026-11-02"]
    assert [b.day for b in in_range([bar(d) for d in days])] == ["2004-01-02", "2026-10-30"]


def yahoo_raw(splits: dict[str, object] | None = None) -> bytes:
    # 2004-01-02 09:30 EST and 2026-10-30 09:30 EDT.
    events: dict[str, object] = {"dividends": {"1": {"amount": 0.5, "date": 1074000000}}}
    if splits is not None:
        events["splits"] = splits
    return json.dumps(
        {
            "chart": {
                "result": [
                    {
                        "timestamp": [1073053800, 1793367000],
                        "events": events,
                        "indicators": {
                            "quote": [
                                {
                                    "open": [111.74, 700.0],
                                    "high": [112.19, 710.0],
                                    "low": [110.73, 690.0],
                                    "close": [111.23, 705.0],
                                }
                            ],
                            "adjclose": [{"adjclose": [80.1, 705.0]}],
                        },
                    }
                ]
            }
        }
    ).encode()


def test_parse_yahoo_dates_in_new_york_and_evidence() -> None:
    parsed = parse_yahoo(yahoo_raw())
    assert [b.day for b in parsed.bars] == ["2004-01-02", "2026-10-30"]
    assert parsed.bars[0].close == 111.23
    assert parsed.adjusted_differs and parsed.dividends == 1 and parsed.splits == []


def test_parse_yahoo_reports_splits() -> None:
    split: dict[str, object] = {"x": {"date": 1793367000, "numerator": 2, "denominator": 1}}
    assert parse_yahoo(yahoo_raw(split)).splits == [
        {"day": "2026-10-30", "numerator": 2, "denominator": 1}
    ]


def cnbc_raw(adjusted: str = "UNADJUSTED") -> bytes:
    row = {
        "open": "111.7400",
        "high": "112.1900",
        "low": "110.7300",
        "close": "111.2300",
        "tradeTime": "20040102000000",
    }
    return json.dumps(
        {"barData": {"priceBars": [row]}, "requestDetails": {"adjusted": adjusted}}
    ).encode()


def test_parse_cnbc() -> None:
    assert parse_cnbc(cnbc_raw()) == [Bar("2004-01-02", 111.74, 112.19, 110.73, 111.23)]


def test_parse_cnbc_refuses_adjusted_series() -> None:
    with pytest.raises(ValueError):
        parse_cnbc(cnbc_raw("ADJUSTED"))


def test_override_replaces_only_that_close() -> None:
    from richletsgo.research.d109.etf import Override, apply_override

    primary = [bar("a", c=10.0), bar("b", c=10.1)]
    secondary = [bar("a", c=10.0), bar("b", c=10.9)]
    out, record = apply_override(primary, secondary, Override("X", "b", 10.1, 10.9, "test"))
    assert out == [bar("a", c=10.0), bar("b", c=10.9)]
    assert (record["primary_close"], record["secondary_close"]) == (10.1, 10.9)


@pytest.mark.parametrize(("day", "expected"), [("b", 10.2), ("z", 10.1)])
def test_override_fails_when_raw_no_longer_matches(day: str, expected: float) -> None:
    from richletsgo.research.d109.etf import Override, apply_override

    with pytest.raises(ValueError):
        apply_override(
            [bar("b", c=10.1)], [bar("b", c=10.9)], Override("X", day, expected, 10.9, "t")
        )


def test_csv_keeps_float_repr() -> None:
    from richletsgo.research.d109.etf import to_csv

    text = to_csv([Bar("2004-01-02", 90.37999725341797, 91.0, 89.0, 90.5)])
    assert text == "date,open,high,low,close\n2004-01-02,90.37999725341797,91.0,89.0,90.5\n"


@pytest.mark.parametrize(
    ("primary", "secondary"),
    [
        ([bar("b", c=10.1)], [bar("b", c=10.8)]),  # second-source value changed
        ([bar("b", c=10.1)], [bar("b", c=10.9), bar("b", c=10.9)]),  # duplicate second row
        ([bar("b", c=10.1), bar("b", c=10.1)], [bar("b", c=10.9)]),  # duplicate primary row
    ],
)
def test_override_requires_approved_values_and_single_rows(
    primary: list[Bar], secondary: list[Bar]
) -> None:
    from richletsgo.research.d109.etf import Override, apply_override

    with pytest.raises(ValueError):
        apply_override(primary, secondary, Override("X", "b", 10.1, 10.9, "t"))


def test_yahoo_stamp_outside_session_hours_refused() -> None:
    from richletsgo.research.d109.etf import _session_day

    assert _session_day(1073053800) == "2004-01-02"  # 14:30 UTC
    with pytest.raises(ValueError):
        _session_day(1073001600)  # 00:00 UTC


def stops(primary: list[Bar], secondary: list[Bar], exceptions: list[object]) -> list[str]:
    from richletsgo.research.d109.etf import freeze_stops

    return freeze_stops(
        "X",
        check(primary, SESSIONS),
        check(secondary, SESSIONS),
        compare(primary, secondary),
        exceptions,  # type: ignore[arg-type]
        secondary,
    )


def exc(day: str, kind: str) -> object:
    from richletsgo.research.d109.etf import Exception_

    return Exception_("X", day, kind, "t", "t")


FULL = [bar(d) for d in SESSIONS]


def test_build_freezes_clean_data() -> None:
    assert stops(FULL, FULL, []) == []


def test_secondary_missing_without_exception_stops() -> None:
    result = stops(FULL, FULL[:2], [])
    assert any("second source missing" in s for s in result)
    assert any("closes not compared" in s for s in result)


def test_secondary_missing_with_exception_freezes() -> None:
    assert stops(FULL, FULL[:2], [exc("2004-01-06", "secondary_missing")]) == []


def test_empty_secondary_stops() -> None:
    assert stops(FULL, [], []) != []


def test_secondary_rejection_without_exception_stops() -> None:
    second = [bar(SESSIONS[0], 10.0, 11.0, 10.2, 10.5)] + FULL[1:]
    assert any("second source rejected" in s for s in stops(FULL, second, []))
    assert stops(FULL, second, [exc(SESSIONS[0], "secondary_rejected")]) == []


def test_primary_missing_or_rejected_stops() -> None:
    assert any("primary missing" in s for s in stops(FULL[:2], FULL, []))
    bad = [bar(SESSIONS[0], c=0.0)] + FULL[1:]
    assert any("primary rejected" in s for s in stops(bad, FULL, []))


def test_unused_exception_stops() -> None:
    assert any(
        "no longer matches" in s for s in stops(FULL, FULL, [exc(SESSIONS[0], "secondary_missing")])
    )


OPEN_BELOW_LOW = bar(SESSIONS[0], 10.0, 11.0, 10.2, 10.5)


def test_duplicate_only_on_excepted_day_stops() -> None:
    second = [bar(SESSIONS[0]), bar(SESSIONS[0])] + FULL[1:]
    result = stops(FULL, second, [exc(SESSIONS[0], "secondary_rejected")])
    assert any("second source rejected" in s for s in result)
    assert any("no longer matches" in s for s in result)


def test_approved_violation_plus_duplicate_stops() -> None:
    second = [OPEN_BELOW_LOW, OPEN_BELOW_LOW] + FULL[1:]
    assert stops(FULL, second, [exc(SESSIONS[0], "secondary_rejected")]) != []


def test_other_violation_on_excepted_day_stops() -> None:
    second = [bar(SESSIONS[0], 10.0, 10.4, 9.0, 10.5)] + FULL[1:]  # high below close
    assert stops(FULL, second, [exc(SESSIONS[0], "secondary_rejected")]) != []
