"""AI 接口层（预留）。

本层定义预测器抽象与特征工程管道，供后续接入机器学习/深度学习/LLM 模型。
框架本身不实现具体模型，仅提供统一契约，策略可通过依赖注入使用。

典型用法（未来）::

    from quant_trader.ai import get_predictor

    predictor = get_predictor("lstm", model_path="models/lstm.pt")
    signal = predictor.predict(features_df)
"""

from quant_trader.ai.base import FeaturePipeline, Predictor, register_predictor, get_predictor

__all__ = ["FeaturePipeline", "Predictor", "register_predictor", "get_predictor"]
