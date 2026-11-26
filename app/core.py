"""港务耗油核查 —— 纯领域逻辑。

不依赖 Flask / sqlite，便于单测。

核心概念
--------
- 一个航次最多 ``MAX_SHIFTS`` 个按时间排列的班次；
- 每班有两份“整份”日志：现用 (current/active) 与备选 (alternative)，
  每份各含整数升的加注量与耗油量；
- 给定每班整份二选一的选择向量后，续算班末存量：
      stock_i = stock_{i-1} + refuel_i - consume_i
  要求每个班末存量都在 [0, capacity] 内，且最终恰好等于实测期末存量；
- 现用账（全部选现用）不闭合时，不作超额与否的比较；
- 闭合账中寻找使总耗油结论翻转、换单数（选备选的班数）最少的方案。

耗油限额比较采用严格大于：总耗油 > 限额 为“超额”，否则（含恰好相等）为“未超额”。
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Sequence

MAX_SHIFTS = 14

CONCLUSION_EXCEEDS = "exceeds"
CONCLUSION_WITHIN = "within"


class AuditError(ValueError):
    """可直接展示给用户的业务/解析错误。"""


class CsvParseError(AuditError):
    pass


# ---------------------------------------------------------------------------
# 数据类型
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Report:
    refuel: int
    consume: int


@dataclass(frozen=True)
class Shift:
    pos: int  # 0-based 次序
    current: Report
    alternative: Report
    label: str = ""
    time_label: str = ""

    @property
    def display_name(self) -> str:
        return self.label or f"第 {self.pos + 1} 班"


@dataclass
class Violation:
    pos: int  # 0-based
    kind: str  # 'below_zero' | 'over_capacity'
    stock: Decimal
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "pos": self.pos,
            "shift_no": self.pos + 1,
            "kind": self.kind,
            "stock": num_to_json(self.stock),
            "message": self.message,
        }


@dataclass
class ClosureResult:
    choices: tuple[int, ...]  # 0=现用, 1=备选
    stocks: list[Decimal | int]
    start_stock: Decimal | int
    computed_final: Decimal | int
    expected_final: Decimal | int
    capacity: Decimal | int
    total_refuel: Decimal | int
    total_consume: Decimal | int
    final_matches: bool
    violations: list[Violation] = field(default_factory=list)

    @property
    def bounds_ok(self) -> bool:
        return not self.violations

    @property
    def closed(self) -> bool:
        return self.final_matches and self.bounds_ok

    def to_dict(self) -> dict[str, Any]:
        return {
            "closed": self.closed,
            "choices": list(self.choices),
            "stocks": [num_to_json(s) for s in self.stocks],
            "start_stock": num_to_json(self.start_stock),
            "computed_final": num_to_json(self.computed_final),
            "expected_final": num_to_json(self.expected_final),
            "final_matches": self.final_matches,
            "bounds_ok": self.bounds_ok,
            "total_refuel": num_to_json(self.total_refuel),
            "total_consume": num_to_json(self.total_consume),
            "violations": [v.to_dict() for v in self.violations],
        }


# ---------------------------------------------------------------------------
# 数值工具
# ---------------------------------------------------------------------------


def num_to_json(value: Decimal | int) -> int | float | str:
    """Decimal 整数输出为 int，其余输出字符串以避免浮点失真。"""
    if isinstance(value, int):
        return value
    if value == value.to_integral_value():
        return int(value)
    return format(value, "f")


def format_liters(value: Decimal | int | str | None) -> str:
    if value is None:
        return "—"
    d = Decimal(str(value))
    if d == d.to_integral_value():
        return f"{int(d):,}"
    return f"{format(d.normalize(), 'f')}"


def parse_nonneg_decimal(raw: Any, field_name: str) -> Decimal:
    text = str(raw if raw is not None else "").strip().replace(",", "")
    if not text:
        raise AuditError(f"{field_name}不能为空")
    try:
        value = Decimal(text)
    except (InvalidOperation, ValueError):
        raise AuditError(f"{field_name}不是有效数字：{raw!r}")
    if not value.is_finite():
        raise AuditError(f"{field_name}必须是有限数字")
    if value < 0:
        raise AuditError(f"{field_name}不能为负数")
    return value


def as_fast_number(value: Decimal | int | str) -> Decimal | int:
    """整数值退化为 int 以大幅加速枚举；非整数保留 Decimal 保证精确。"""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    d = value if isinstance(value, Decimal) else Decimal(str(value))
    if d == d.to_integral_value():
        return int(d)
    return d


_INT_RE = re.compile(r"^[+-]?\d+$")


def parse_int_liters(raw: Any, where: str) -> int:
    """CSV 中的加注量/耗油量：必须是整数升且非负。"""
    if raw is None:
        raise CsvParseError(f"{where}缺少数值")
    text = str(raw).strip().replace(",", "").replace(" ", "")
    if not text:
        raise CsvParseError(f"{where}数值为空")
    if not _INT_RE.match(text):
        raise CsvParseError(f"{where}必须是整数升，收到 {raw!r}")
    value = int(text)
    if value < 0:
        raise CsvParseError(f"{where}不能为负数（收到 {value}）")
    return value


def conclusion_of(total_consume: Decimal, limit: Decimal) -> str:
    return CONCLUSION_EXCEEDS if total_consume > limit else CONCLUSION_WITHIN


def conclusion_zh(code: str) -> str:
    return "超额（总耗油 > 限额）" if code == CONCLUSION_EXCEEDS else "未超额（总耗油 ≤ 限额）"


# ---------------------------------------------------------------------------
# CSV 解析
# ---------------------------------------------------------------------------


def _norm_header(value: Any) -> str:
    return re.sub(r"[\s_\-./\\()（）\[\]【】:：*?？!！]+", "", str(value or "").strip().lower())


_ALIASES: dict[str, list[str]] = {
    "seq": ["班次", "班号", "序号", "班别", "shift", "shiftno", "shiftindex", "no", "num", "index", "#"],
    "time": ["时间", "时刻", "日期时间", "日期", "time", "datetime", "date", "timestamp"],
    "cur_refuel": [
        "现用加注量", "现用加注", "现用加油量", "现用加油", "当前加注量", "当前加注",
        "本轮加注量", "currentrefuel", "currefuel", "activerefuel", "currentbunker",
        "currentbunkering", "refuelcurrent", "currentrefueling", "currentfueladded",
    ],
    "cur_consume": [
        "现用耗油量", "现用耗油", "现用油耗", "当前耗油量", "当前耗油", "当前油耗",
        "currentconsume", "curconsume", "activeconsume", "currentconsumption",
        "currentfuelconsumed", "currentfueluse",
    ],
    "alt_refuel": [
        "备选加注量", "备选加注", "备选加油量", "备选加油", "备用加注量", "备用加注",
        "alternativerefuel", "altrefuel", "alternaterefuel", "alternativebunker",
        "altbunker", "alternativerefueling", "altfueladded",
    ],
    "alt_consume": [
        "备选耗油量", "备选耗油", "备选油耗", "备用耗油量", "备用耗油",
        "alternativeconsume", "altconsume", "alternateconsume",
        "alternativeconsumption", "altconsumption", "altfuelconsumed", "altfueluse",
    ],
}

_ALIAS_MAP = {_norm_header(alias): key for key, aliases in _ALIASES.items() for alias in aliases}

_REFUEL_TOKENS = ("加注", "加油", "bunker", "refuel", "fueladded")
_CONSUME_TOKENS = ("耗油", "油耗", "消耗", "consum", "fueluse", "fuelused")
_ALT_TOKENS = ("备选", "备用", "alternat", "alt", "second")
_CUR_TOKENS = ("现用", "当前", "active", "current", "cur", "primary")
_TYPE_TOKENS = ("日志类型", "记录类型", "报告类型", "日志类别", "类型", "类别", "日志", "logtype", "type", "source", "kind")


def _has_any(header: str, tokens: Sequence[str]) -> bool:
    return any(t in header for t in tokens)


def _map_wide_columns(header: list[str]) -> dict[str, int] | None:
    """把表头映射到字段列号；四个油量字段齐全才返回。"""
    normed = [_norm_header(h) for h in header]
    mapping: dict[str, int] = {}

    # 1) 别名精确匹配
    for idx, h in enumerate(normed):
        key = _ALIAS_MAP.get(h)
        if key and key not in mapping:
            mapping[key] = idx

    needed = ("cur_refuel", "cur_consume", "alt_refuel", "alt_consume")
    if all(k in mapping for k in needed):
        return mapping

    # 2) 关键词推断（处理 “本班现用燃油加注(L)” 之类的表头）
    guesses: dict[str, list[int]] = {k: [] for k in needed}
    for idx, h in enumerate(normed):
        is_refuel = _has_any(h, _REFUEL_TOKENS)
        is_consume = _has_any(h, _CONSUME_TOKENS)
        is_alt = _has_any(h, _ALT_TOKENS)
        is_cur = _has_any(h, _CUR_TOKENS) or not is_alt
        if is_refuel and not is_consume:
            if is_alt:
                guesses["alt_refuel"].append(idx)
            elif is_cur:
                guesses["cur_refuel"].append(idx)
        elif is_consume and not is_refuel:
            if is_alt:
                guesses["alt_consume"].append(idx)
            elif is_cur:
                guesses["cur_consume"].append(idx)

    for key, candidates in guesses.items():
        if key not in mapping and len(candidates) == 1:
            mapping[key] = candidates[0]

    if all(k in mapping for k in needed):
        return mapping
    return None


def _is_long_format(header: list[str]) -> bool:
    normed = [_norm_header(h) for h in header]
    has_type = any(_has_any(h, _TYPE_TOKENS) for h in normed)
    has_refuel = any(_has_any(h, _REFUEL_TOKENS) for h in normed)
    has_consume = any(_has_any(h, _CONSUME_TOKENS) for h in normed)
    return has_type and has_refuel and has_consume


def _decode_csv(raw_bytes: bytes) -> str:
    for encoding in ("utf-8-sig", "gb18030", "latin-1"):
        try:
            return raw_bytes.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def parse_csv_bytes(data: bytes) -> list[Shift]:
    return parse_csv_text(_decode_csv(data))


def parse_csv_text(text: str) -> list[Shift]:
    if not text or not text.strip():
        raise CsvParseError("上传的 CSV 内容为空")

    rows = [row for row in csv.reader(io.StringIO(text)) if any(cell.strip() for cell in row)]
    if not rows:
        raise CsvParseError("上传的 CSV 没有有效行")

    header = [c.strip() for c in rows[0]]

    if _is_long_format(header):
        shifts = _parse_long(rows)
    else:
        mapping = _map_wide_columns(header)
        if mapping is not None:
            shifts = _parse_wide(rows[1:], mapping, header)
        else:
            # 无表头 / 表头无法识别时的位置兜底
            positional = _positional_mapping(len(header))
            if positional is not None and _row_looks_numeric(header):
                shifts = _parse_wide(rows, positional, header, headerless=True)
            elif positional is not None and len(rows) > 1 and _row_looks_numeric(rows[1]):
                shifts = _parse_wide(rows[1:], positional, header)
            else:
                raise CsvParseError(
                    "无法识别 CSV 表头：需要包含现用/备选各自的加注量与耗油量列"
                    "（例如：班次,时间,现用加注量,现用耗油量,备选加注量,备选耗油量）"
                )

    if not shifts:
        raise CsvParseError("CSV 中没有解析到任何班次数据")
    if len(shifts) > MAX_SHIFTS:
        raise CsvParseError(f"最多允许 {MAX_SHIFTS} 个班，当前解析到 {len(shifts)} 个班")
    return shifts


def _row_looks_numeric(row: list[str]) -> bool:
    ints = 0
    for cell in row:
        if _INT_RE.match(cell.strip().replace(",", "")):
            ints += 1
    return ints >= 4


def _positional_mapping(ncols: int) -> dict[str, int] | None:
    if ncols == 4:
        return {"cur_refuel": 0, "cur_consume": 1, "alt_refuel": 2, "alt_consume": 3}
    if ncols == 5:
        return {"seq": 0, "cur_refuel": 1, "cur_consume": 2, "alt_refuel": 3, "alt_consume": 4}
    if ncols == 6:
        return {
            "seq": 0, "time": 1,
            "cur_refuel": 2, "cur_consume": 3,
            "alt_refuel": 4, "alt_consume": 5,
        }
    return None


def _cell(row: list[str], idx: int | None) -> str:
    if idx is None or idx >= len(row):
        return ""
    return row[idx]


def _parse_wide(
    data_rows: list[list[str]],
    mapping: dict[str, int],
    header: list[str],
    *,
    headerless: bool = False,
) -> list[Shift]:
    shifts: list[Shift] = []
    for row_i, row in enumerate(data_rows, start=1 if headerless else 2):
        if not any(c.strip() for c in row):
            continue
        where = f"CSV 第 {row_i} 行"
        try:
            cur_r = parse_int_liters(_cell(row, mapping.get("cur_refuel")), f"{where} 现用加注量")
            cur_c = parse_int_liters(_cell(row, mapping.get("cur_consume")), f"{where} 现用耗油量")
            alt_r = parse_int_liters(_cell(row, mapping.get("alt_refuel")), f"{where} 备选加注量")
            alt_c = parse_int_liters(_cell(row, mapping.get("alt_consume")), f"{where} 备选耗油量")
        except CsvParseError:
            raise

        seq_text = _cell(row, mapping.get("seq")).strip()
        time_text = _cell(row, mapping.get("time")).strip()
        label = f"第 {len(shifts) + 1} 班"
        if seq_text:
            label = f"第 {seq_text} 班" if _INT_RE.match(seq_text) else seq_text
        shifts.append(
            Shift(
                pos=len(shifts),
                current=Report(cur_r, cur_c),
                alternative=Report(alt_r, alt_c),
                label=label,
                time_label=time_text,
            )
        )
    return shifts


def _parse_long(rows: list[list[str]]) -> list[Shift]:
    header = rows[0]
    normed = [_norm_header(h) for h in header]

    type_idx = next((i for i, h in enumerate(normed) if _has_any(h, _TYPE_TOKENS)), None)
    seq_idx = next((i for i, h in enumerate(normed) if _ALIAS_MAP.get(h) == "seq"), None)
    time_idx = next((i for i, h in enumerate(normed) if _ALIAS_MAP.get(h) == "time"), None)
    refuel_idx = consume_idx = None
    for i, h in enumerate(normed):
        is_refuel = _has_any(h, _REFUEL_TOKENS)
        is_consume = _has_any(h, _CONSUME_TOKENS)
        if is_refuel and not is_consume and refuel_idx is None:
            refuel_idx = i
        if is_consume and not is_refuel and consume_idx is None:
            consume_idx = i
    if type_idx is None or refuel_idx is None or consume_idx is None:
        raise CsvParseError("长表格式需要：班次/类型、加注量、耗油量列")

    groups: list[dict[str, Any]] = []
    by_key: dict[str, dict[str, Any]] = {}

    for row_i, row in enumerate(rows[1:], start=2):
        if not any(c.strip() for c in row):
            continue
        type_text = _cell(row, type_idx)
        t_norm = _norm_header(type_text)
        if _has_any(t_norm, _ALT_TOKENS) or "备选" in type_text or "备用" in type_text:
            kind = "alt"
        elif _has_any(t_norm, _CUR_TOKENS) or "现用" in type_text:
            kind = "cur"
        else:
            raise CsvParseError(f"CSV 第 {row_i} 行日志类型无法识别：{type_text!r}（应为 现用/备选）")

        key = _cell(row, seq_idx).strip() if seq_idx is not None else f"__pair_{len(groups) // 2}"
        if not key:
            key = f"__row_{row_i}"
        if key not in by_key:
            group = {"key": key, "rows": {}, "time": _cell(row, time_idx).strip() if time_idx is not None else ""}
            by_key[key] = group
            groups.append(group)
        else:
            group = by_key[key]
        where = f"CSV 第 {row_i} 行"
        group["rows"][kind] = Report(
            parse_int_liters(_cell(row, refuel_idx), f"{where} 加注量"),
            parse_int_liters(_cell(row, consume_idx), f"{where} 耗油量"),
        )

    shifts: list[Shift] = []
    for group in groups:
        reports = group["rows"]
        if "cur" not in reports or "alt" not in reports:
            raise CsvParseError(f"班次 {group['key']} 必须同时有现用与备选两行日志")
        key = group["key"]
        label = f"第 {key} 班" if _INT_RE.match(key) else key
        shifts.append(
            Shift(
                pos=len(shifts),
                current=reports["cur"],
                alternative=reports["alt"],
                label=label if not key.startswith("__") else f"第 {len(shifts) + 1} 班",
                time_label=group["time"],
            )
        )
    return shifts


def shifts_from_dicts(items: Iterable[dict[str, Any]]) -> list[Shift]:
    """供 JSON API 使用的结构化输入。"""

    def pick(item: dict[str, Any], *keys: str) -> Any:
        for key in keys:
            if key in item and item[key] is not None:
                return item[key]
        return None

    shifts: list[Shift] = []
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            raise AuditError(f"第 {i + 1} 个班次不是对象")
        cur_r = parse_int_liters(
            pick(item, "cur_refuel", "current_refuel", "active_refuel", "cur_bunkering"),
            f"第 {i + 1} 班现用加注量",
        )
        cur_c = parse_int_liters(
            pick(item, "cur_consume", "current_consume", "active_consume", "current_consumption", "cur_consumption"),
            f"第 {i + 1} 班现用耗油量",
        )
        alt_r = parse_int_liters(
            pick(item, "alt_refuel", "alternative_refuel", "alternate_refuel", "alt_bunkering"),
            f"第 {i + 1} 班备选加注量",
        )
        alt_c = parse_int_liters(
            pick(item, "alt_consume", "alternative_consume", "alternate_consume", "alt_consumption", "alternative_consumption"),
            f"第 {i + 1} 班备选耗油量",
        )
        shifts.append(Shift(i, Report(cur_r, cur_c), Report(alt_r, alt_c), label=f"第 {i + 1} 班"))
    if not shifts:
        raise AuditError("班次数据为空")
    if len(shifts) > MAX_SHIFTS:
        raise AuditError(f"最多允许 {MAX_SHIFTS} 个班，当前有 {len(shifts)} 个班")
    return shifts


# ---------------------------------------------------------------------------
# 闭合核算
# ---------------------------------------------------------------------------


def evaluate_choices(
    shifts: Sequence[Shift],
    initial_stock: Decimal,
    final_stock: Decimal,
    capacity: Decimal,
    choices: Sequence[int] | None = None,
) -> ClosureResult:
    if choices is None:
        choices = [0] * len(shifts)
    if len(choices) != len(shifts):
        raise AuditError("选择向量长度与班次数不一致")

    start_num = as_fast_number(initial_stock)
    final_num = as_fast_number(final_stock)
    capacity_num = as_fast_number(capacity)

    stocks: list[Decimal] = []
    violations: list[Violation] = []
    stock: Decimal | int = start_num
    total_refuel: Decimal | int = 0
    total_consume: Decimal | int = 0

    for i, shift in enumerate(shifts):
        use_alt = int(choices[i]) == 1
        report = shift.alternative if use_alt else shift.current
        total_refuel += report.refuel
        total_consume += report.consume
        stock = stock + report.refuel - report.consume
        stocks.append(stock)
        if stock < 0:
            violations.append(
                Violation(i, "below_zero", Decimal(str(stock)), f"{shift.display_name}班末存量 {format_liters(stock)} L 小于 0（油耗超出可用存量）")
            )
        elif stock > capacity_num:
            violations.append(
                Violation(i, "over_capacity", Decimal(str(stock)), f"{shift.display_name}班末存量 {format_liters(stock)} L 超过舱容量 {format_liters(capacity_num)} L")
            )

    final_matches = stock == final_num
    return ClosureResult(
        choices=tuple(int(c) for c in choices),
        stocks=stocks,
        start_stock=start_num,
        computed_final=stock,
        expected_final=final_num,
        capacity=capacity_num,
        total_refuel=total_refuel,
        total_consume=total_consume,
        final_matches=final_matches,
        violations=violations,
    )


# ---------------------------------------------------------------------------
# 最少换班搜索
# ---------------------------------------------------------------------------


def _mask_to_swaps(mask: int, n: int) -> list[int]:
    return [i for i in range(n) if mask & (1 << i)]


def find_min_swap_plan(
    shifts: Sequence[Shift],
    initial_stock: Decimal,
    final_stock: Decimal,
    capacity: Decimal,
    fuel_limit: Decimal,
    verified_positions: Iterable[int] | None = None,
) -> dict[str, Any]:
    """枚举全部 2^n 种整份选择（n<=14），找换班最少的反向结论闭合账。"""
    n = len(shifts)
    verified = {int(p) for p in (verified_positions or [])}
    bad = [p for p in verified if p < 0 or p >= n]
    if bad:
        raise AuditError(f"核实班次超出范围：{[p + 1 for p in bad]}")
    verified_mask = sum(1 << p for p in verified)

    initial_num = as_fast_number(initial_stock)
    final_num = as_fast_number(final_stock)
    capacity_num = as_fast_number(capacity)
    limit_num = as_fast_number(fuel_limit)

    baseline = evaluate_choices(shifts, initial_num, final_num, capacity_num, [0] * n)
    result: dict[str, Any] = {
        "comparable": baseline.closed,
        "baseline": _baseline_dict(baseline, limit_num),
        "verified_positions": sorted(verified),
        "found": False,
        "plan": None,
        "min_swap_count": None,
        "tied_min_plan_count": 0,
        "searched_combinations": 1 << n,
    }
    if not baseline.closed:
        result["reason_code"] = "baseline_not_closed"
        result["reason"] = "现用账不闭合，按要求不作耗油结论比较，也不进行换班翻转搜索。"
        return result

    baseline_code = conclusion_of(baseline.total_consume, limit_num)
    target_code = CONCLUSION_WITHIN if baseline_code == CONCLUSION_EXCEEDS else CONCLUSION_EXCEEDS
    result["baseline_conclusion"] = baseline_code
    result["target_conclusion"] = target_code

    best_key: tuple[int, tuple[int, ...]] | None = None
    best_eval: ClosureResult | None = None
    best_swaps: list[int] = []
    min_count: int | None = None
    tied = 0
    feasible_opposite = 0

    for mask in range(1 << n):
        if mask & verified_mask:
            continue  # 已核实的现用班报不得换备选
        swaps = _mask_to_swaps(mask, n)
        choices = [(mask >> i) & 1 for i in range(n)]
        evaluated = evaluate_choices(shifts, initial_num, final_num, capacity_num, choices)
        if not evaluated.closed:
            continue
        code = conclusion_of(evaluated.total_consume, limit_num)
        if code != target_code:
            continue
        feasible_opposite += 1
        key = (len(swaps), tuple(swaps))
        if min_count is None or len(swaps) < min_count:
            min_count = len(swaps)
            best_key = key
            best_eval = evaluated
            best_swaps = swaps
            tied = 1
        elif len(swaps) == min_count:
            tied += 1
            if best_key is None or key < best_key:
                best_key = key
                best_eval = evaluated
                best_swaps = swaps

    result["feasible_opposite_count"] = feasible_opposite

    if best_eval is None:
        result["reason_code"] = "no_opposite_plan"
        if verified:
            result["reason"] = (
                "在当前已核实班次不得更换的条件下，枚举全部闭合账后，"
                "找不到结论相反的方案。"
            )
        else:
            result["reason"] = "枚举全部闭合账后，找不到换单后结论相反的方案。"
        return result

    plan = _plan_dict(best_swaps, best_eval, limit_num, baseline_code)
    result.update(
        {
            "found": True,
            "plan": plan,
            "min_swap_count": len(best_swaps),
            "tied_min_plan_count": tied,
        }
    )
    return result


def _baseline_dict(baseline: ClosureResult, fuel_limit: Decimal) -> dict[str, Any]:
    d = baseline.to_dict()
    code = conclusion_of(baseline.total_consume, fuel_limit)
    d["conclusion"] = code
    d["conclusion_zh"] = conclusion_zh(code)
    d["fuel_limit"] = num_to_json(fuel_limit)
    d["total_consume_display"] = format_liters(baseline.total_consume)
    d["excess_liters"] = num_to_json(max(Decimal(0), baseline.total_consume - fuel_limit))
    return d


def _plan_dict(
    swaps: list[int],
    evaluated: ClosureResult,
    fuel_limit: Decimal,
    baseline_code: str,
) -> dict[str, Any]:
    code = conclusion_of(evaluated.total_consume, fuel_limit)
    return {
        "swaps": swaps,
        "swap_shift_nos": [p + 1 for p in swaps],
        "swap_count": len(swaps),
        "total_consume": num_to_json(evaluated.total_consume),
        "total_consume_display": format_liters(evaluated.total_consume),
        "total_refuel": num_to_json(evaluated.total_refuel),
        "conclusion": code,
        "conclusion_zh": conclusion_zh(code),
        "opposite_to": baseline_code,
        "stocks": [num_to_json(s) for s in evaluated.stocks],
        "closure": evaluated.to_dict(),
    }


def plan_usability(swaps: Sequence[int], verified_positions: Iterable[int]) -> dict[str, Any]:
    """旧方案相对当前核实状态是否仍可使用。"""
    verified = {int(p) for p in verified_positions}
    conflicts = sorted(p for p in swaps if p in verified)
    return {
        "usable": not conflicts,
        "conflicts": conflicts,
        "conflict_shift_nos": [p + 1 for p in conflicts],
    }
