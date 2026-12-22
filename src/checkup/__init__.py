# -*- coding: utf-8 -*-
"""交易者行为体检 · 只算过去，不预测，不给交易建议。

公开入口：
    python -m checkup            # 起 MCP 服务（stdio）
    checkup                      # 装好后等价命令
"""
from .core import VERSION  # noqa: F401

__version__ = "0.1.0"
