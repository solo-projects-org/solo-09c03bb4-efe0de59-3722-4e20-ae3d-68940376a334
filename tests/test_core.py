"""核心算法测试：解析、闭合、最少换班、核实约束。"""

from decimal import Decimal
from pathlib import Path

import pytest

from app import core
from app.sample_data import sample_bytes

ASSETS = Path(__file__).resolve().parent.parent / "app" / "assets"


def D(x):
    return Decimal(str(x))


def load_sample():
    return core.parse_csv_bytes(sample_bytes("sample"))


def test_sample_parses_five_shifts_with_integer_liters():
    shifts = load_sample()
    assert len(shifts) == 5
    assert shifts[0].current == core.Report(400, 300)
    assert shifts[2].alternative == core.Report(350, 100)
    assert shifts[0].time_label == "08:00"


def test_sample_baseline_closed_and_excessive():
    shifts = load_sample()
    base = core.evaluate_choices(shifts, D(1000), D(720), D(2000))
    assert base.closed is True
    assert base.stocks == [D(1100), D(900), D(1150), D(800), D(720)]
    assert base.total_consume == D(1780)
    assert core.conclusion_of(base.total_consume, D(1650)) == core.CONCLUSION_EXCEEDS


def test_minimal_flip_is_shift_3():
    shifts = load_sample()
    result = core.find_min_swap_plan(shifts, D(1000), D(720), D(2000), D(1650))
    assert result["comparable"] is True
    assert result["found"] is True
    assert result["min_swap_count"] == 1
    assert result["plan"]["swap_shift_nos"] == [3]
    assert D(result["plan"]["total_consume"]) == D(1630)
    assert result["plan"]["conclusion"] == core.CONCLUSION_WITHIN


def test_verify_shift3_forces_next_best_pair_1_4():
    shifts = load_sample()
    result = core.find_min_swap_plan(
        shifts, D(1000), D(720), D(2000), D(1650), verified_positions=[2]
    )
    assert result["found"] is True
    assert result["min_swap_count"] == 2
    assert result["plan"]["swap_shift_nos"] == [1, 4]
    assert D(result["plan"]["total_consume"]) == D(1630)
    # 方案自身必须闭合
    assert result["plan"]["closure"]["closed"] is True


def test_verify_shift3_and_shift1_leaves_no_plan():
    shifts = load_sample()
    result = core.find_min_swap_plan(
        shifts, D(1000), D(720), D(2000), D(1650), verified_positions=[0, 2]
    )
    assert result["found"] is False
    assert result["reason_code"] == "no_opposite_plan"


def test_unclosed_baseline_blocks_comparison():
    shifts = core.parse_csv_bytes((ASSETS / "sample_unclosed.csv").read_bytes())
    assert len(shifts) == 4
    base = core.evaluate_choices(shifts, D(500), D(600), D(800))
    assert base.closed is False
    assert any(v.kind == "over_capacity" and v.pos == 1 for v in base.violations)

    result = core.find_min_swap_plan(shifts, D(500), D(600), D(800), D(900))
    assert result["comparable"] is False
    assert result["found"] is False
    assert result["reason_code"] == "baseline_not_closed"


def test_final_stock_mismatch_is_not_closed():
    shifts = load_sample()
    base = core.evaluate_choices(shifts, D(1000), D(700), D(2000))
    assert base.final_matches is False
    assert base.closed is False


def test_negative_stock_detected():
    shifts = [
        core.Shift(0, core.Report(0, 100), core.Report(0, 0)),
    ]
    base = core.evaluate_choices(shifts, D(50), D(-50), D(1000))
    assert any(v.kind == "below_zero" for v in base.violations)
    assert base.closed is False


def test_more_than_14_shifts_rejected():
    rows = ["班次,现用加注量,现用耗油量,备选加注量,备选耗油量"]
    for i in range(15):
        rows.append(f"{i+1},0,10,0,10")
    with pytest.raises(core.CsvParseError, match="最多允许 14"):
        core.parse_csv_text("\n".join(rows))


def test_non_integer_liters_rejected_with_row_info():
    csv_text = (
        "班次,现用加注量,现用耗油量,备选加注量,备选耗油量\n"
        "1,12.5,10,0,8\n"
    )
    with pytest.raises(core.CsvParseError, match="整数升"):
        core.parse_csv_text(csv_text)


def test_english_headers_and_positional_fallback():
    csv_text = (
        "shift,cur_refuel,cur_consume,alt_refuel,alt_consume\n"
        "1,10,20,5,15\n"
        "2,30,10,30,10\n"
    )
    shifts = core.parse_csv_text(csv_text)
    assert shifts[0].current == core.Report(10, 20)
    assert shifts[1].alternative == core.Report(30, 10)

    # 无表头 5 列位置兜底
    no_header = "1,10,20,5,15\n2,30,10,30,10\n"
    shifts2 = core.parse_csv_text(no_header)
    assert len(shifts2) == 2
    assert shifts2[0].current.refuel == 10


def test_opposite_direction_when_baseline_within_limit():
    # 期初 0、舱容 1000：现用每班耗油 100、加注 100，期末 0，总耗油 200 <= 300。
    # 备选耗油更大但加注等量变大，存量轨迹不变，换 1 张使总耗油 > 300。
    shifts = [
        core.Shift(0, core.Report(100, 100), core.Report(250, 250)),
        core.Shift(1, core.Report(100, 100), core.Report(100, 100)),
    ]
    result = core.find_min_swap_plan(shifts, D(0), D(0), D(1000), D(300))
    assert result["baseline"]["conclusion"] == "within"
    assert result["found"] is True
    assert result["min_swap_count"] == 1
    assert result["plan"]["total_consume"] == 350
    assert result["plan"]["conclusion"] == "exceeds"


def test_plan_usability_detects_verified_conflict():
    usability = core.plan_usability([2, 5], verified_positions=[5])
    assert usability["usable"] is False
    assert usability["conflict_shift_nos"] == [6]
    assert core.plan_usability([1], [3])["usable"] is True


def test_long_format_csv():
    csv_text = (
        "班次,日志类型,加注量,耗油量\n"
        "1,现用,400,300\n"
        "1,备选,250,250\n"
        "2,现用,200,400\n"
        "2,备选,200,420\n"
    )
    shifts = core.parse_csv_text(csv_text)
    assert len(shifts) == 2
    assert shifts[0].current == core.Report(400, 300)
    assert shifts[0].alternative == core.Report(250, 250)
    assert shifts[1].alternative.consume == 420


def test_bie_header_is_not_misclassified_as_long_format():
    csv_text = (
        "班别,现用加注量,现用耗油量,备选加注量,备选耗油量\n"
        "1,10,20,5,15\n"
    )
    shifts = core.parse_csv_text(csv_text)
    assert len(shifts) == 1
    assert shifts[0].current == core.Report(10, 20)
    assert shifts[0].alternative == core.Report(5, 15)


def test_exactly_14_shifts_accepted_and_search_fast():
    import time

    rows = ["班次,现用加注量,现用耗油量,备选加注量,备选耗油量"]
    # 等量加注耗油，存量恒定 500；备选第 7 班耗油少 40 且加注同步少 40
    for i in range(14):
        if i == 6:
            rows.append(f"{i+1},100,100,60,60")
        else:
            rows.append(f"{i+1},100,100,100,100")
    shifts = core.parse_csv_text("\n".join(rows))
    assert len(shifts) == 14
    started = time.monotonic()
    result = core.find_min_swap_plan(shifts, D(500), D(500), D(2000), D(1400 - 10))
    elapsed = time.monotonic() - started
    assert elapsed < 5.0
    assert result["found"] is True
    assert result["min_swap_count"] == 1
    assert result["plan"]["swap_shift_nos"] == [7]
    assert result["searched_combinations"] == 2 ** 14
