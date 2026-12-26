"""行业分散约束测试：单行业入选上限。"""

from __future__ import annotations

from pathlib import Path

import pytest

from quant_trader.strategy.multi_factor import MultiFactorStrategy


def _write_industry_csv(tmp_path: Path) -> Path:
    path = tmp_path / "sw_members.csv"
    rows = [
        "code,name,industry_code,industry_name",
        "600001,甲,801010,电子",
        "600002,乙,801010,电子",
        "600003,丙,801010,电子",
        "600004,丁,801020,医药",
        "600005,戊,801020,医药",
        "600006,己,801030,银行",
    ]
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return path


def _strategy(industry_file: Path, cap: int) -> MultiFactorStrategy:
    return MultiFactorStrategy(
        {"industry_file": str(industry_file), "max_per_industry": cap}
    )


def test_industry_cap_disabled_keeps_all(tmp_path: Path) -> None:
    """上限为 0 时不限制，顺序原样返回。"""

    strategy = _strategy(_write_industry_csv(tmp_path), 0)
    ranked = ["600001.SH", "600002.SH", "600003.SH", "600004.SH"]
    assert strategy._apply_industry_cap(ranked) == ranked


def test_industry_cap_limits_per_industry(tmp_path: Path) -> None:
    """每个行业最多保留 cap 只，优先保留排名靠前的。"""

    strategy = _strategy(_write_industry_csv(tmp_path), 2)
    ranked = [
        "600001.SH",  # 电子 第 1
        "600002.SH",  # 电子 第 2
        "600003.SH",  # 电子 第 3 → 超限剔除
        "600004.SH",  # 医药 第 1
        "600005.SH",  # 医药 第 2
        "600006.SH",  # 银行 第 1
    ]
    kept = strategy._apply_industry_cap(ranked)
    assert kept == ["600001.SH", "600002.SH", "600004.SH", "600005.SH", "600006.SH"]


def test_industry_cap_counts_unmapped_together(tmp_path: Path) -> None:
    """无行业映射的标的归入「未分类」，同样受上限约束，避免绕过分散限制。"""

    strategy = _strategy(_write_industry_csv(tmp_path), 1)
    ranked = ["999001.SH", "999002.SH", "600001.SH"]
    kept = strategy._apply_industry_cap(ranked)
    assert kept == ["999001.SH", "600001.SH"]


def test_industry_cap_can_fill_target_count(tmp_path: Path) -> None:
    """限制单行业后仍能凑满持仓数（只要池子里行业足够分散）。"""

    strategy = _strategy(_write_industry_csv(tmp_path), 1)
    ranked = ["600001.SH", "600002.SH", "600004.SH", "600005.SH", "600006.SH"]
    kept = strategy._apply_industry_cap(ranked)[:2]
    assert kept == ["600001.SH", "600004.SH"]


def test_industry_file_missing_does_not_crash() -> None:
    """行业文件缺失时整池无映射，退化为不施加约束（而不是把全部标的当同一行业限制死）。"""

    strategy = MultiFactorStrategy(
        {"industry_file": "/no/such/file.csv", "max_per_industry": 1}
    )
    kept = strategy._apply_industry_cap(["600001.SH", "600002.SH"])
    assert kept == ["600001.SH", "600002.SH"]


def test_industry_cap_skipped_for_non_stock_pool(tmp_path: Path) -> None:
    """整池是 ETF / 指数（无股票行业映射）时不约束，避免误伤行业轮动的标的池。"""

    strategy = _strategy(_write_industry_csv(tmp_path), 1)
    etfs = ["512880.SH", "159915.SZ", "510300.SH"]
    assert strategy._apply_industry_cap(etfs) == etfs


# ---------------------------------------------------------------- 软惩罚模式
def _penalty_strategy(industry_file: Path, penalty: float) -> MultiFactorStrategy:
    """软惩罚策略：显式关闭硬上限，避免被多因子默认的 cap2 天花板挡住。"""

    return MultiFactorStrategy(
        {
            "industry_file": str(industry_file),
            "industry_penalty": penalty,
            "max_per_industry": 0,
        }
    )


def test_penalty_pushes_crowded_industry_back(tmp_path: Path) -> None:
    """同行业重复项按分数跨度扣减：λ=1 时第 2 只被压到异行业标的之下。"""

    strategy = _penalty_strategy(_write_industry_csv(tmp_path), 1.0)
    scored = [
        ("600001.SH", 0.90),  # 电子 第 1 → 归一 1.0，选中
        ("600002.SH", 0.88),  # 电子 第 2 → 归一 0.9，扣 1.0 后 -0.1
        ("600004.SH", 0.70),  # 医药 第 1 → 归一 0.0，胜出
    ]
    picked = strategy._rank_with_industry_penalty(scored, 2)
    assert picked == ["600001.SH", "600004.SH"]


def test_penalty_keeps_high_score_when_alternatives_exhausted(tmp_path: Path) -> None:
    """异行业候选不足时，高分标的即使挤在同一行业也仍会入选（这是与硬上限的核心差异）。"""

    strategy = _penalty_strategy(_write_industry_csv(tmp_path), 1.0)
    scored = [
        ("600001.SH", 0.90),
        ("600002.SH", 0.85),
        ("600003.SH", 0.80),
    ]
    picked = strategy._rank_with_industry_penalty(scored, 3)
    assert picked == ["600001.SH", "600002.SH", "600003.SH"]


def test_penalty_disabled_falls_back_to_plain_ranking(tmp_path: Path) -> None:
    """惩罚强度为 0 时按输入顺序（调用方已按分数排好）直接截断。"""

    strategy = _penalty_strategy(_write_industry_csv(tmp_path), 0.0)
    scored = [("600001.SH", 0.9), ("600004.SH", 0.7), ("600002.SH", 0.5)]
    assert strategy._rank_with_industry_penalty(scored, 2) == ["600001.SH", "600004.SH"]
