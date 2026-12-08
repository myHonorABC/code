"""AI 预测器与特征管道抽象。

设计目标：让策略以统一方式消费 AI 信号，而不关心底层是传统 ML、深度学习
还是 LLM。具体模型实现只需继承 ``Predictor`` 并注册即可。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path

import pandas as pd


class FeaturePipeline(ABC):
    """特征工程管道抽象。

    负责将原始行情 DataFrame 转换为模型输入特征。子类可实现技术指标、
    因子计算、标准化等步骤。
    """

    @abstractmethod
    def transform(self, bars: pd.DataFrame) -> pd.DataFrame:
        """输入原始 K 线，输出特征矩阵。"""
        raise NotImplementedError

    def fit(self, bars: pd.DataFrame) -> "FeaturePipeline":
        """可选：拟合标准化参数等。默认返回自身。"""
        return self


class Predictor(ABC):
    """预测器抽象基类。

    约定：
    - ``fit``：训练（离线使用，回测中通常不调用）
    - ``predict``：对特征矩阵输出预测信号（如未来收益、涨跌概率）
    - ``load`` / ``save``：模型持久化
    """

    name: str = "base"

    def __init__(self, model_path: str | Path | None = None) -> None:
        self.model_path = Path(model_path) if model_path else None
        self._loaded = False

    @abstractmethod
    def fit(self, features: pd.DataFrame, target: pd.Series) -> None:
        """训练模型。"""
        raise NotImplementedError

    @abstractmethod
    def predict(self, features: pd.DataFrame) -> pd.Series:
        """输出预测信号，索引与输入对齐。"""
        raise NotImplementedError

    def load(self) -> None:
        """从 ``model_path`` 加载模型。子类实现具体逻辑。"""
        if self.model_path is None or not self.model_path.exists():
            raise FileNotFoundError(f"模型文件不存在: {self.model_path}")
        self._loaded = True

    def save(self) -> None:
        """保存模型到 ``model_path``。子类实现具体逻辑。"""
        raise NotImplementedError

    @property
    def is_loaded(self) -> bool:
        return self._loaded


# ---------- 预测器注册表 ----------
_PREDICTORS: dict[str, type[Predictor]] = {}


def register_predictor(cls: type[Predictor]) -> type[Predictor]:
    """预测器注册装饰器。"""

    _PREDICTORS[cls.name] = cls
    return cls


def get_predictor(name: str, **kwargs) -> Predictor:
    """按名称实例化预测器。"""

    if name not in _PREDICTORS:
        raise KeyError(f"未注册的预测器: {name}，可用: {list(_PREDICTORS)}")
    return _PREDICTORS[name](**kwargs)
