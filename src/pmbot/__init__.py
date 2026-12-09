"""pmbot - an automated trading system for Polymarket.

Modules
-------
``config``       configuration model and validation
``errors``       exception hierarchy
``models``       domain models (books, orders, positions)
``http``         resilient HTTP transport (retries, rate limit, breaker)
``clients``      Polymarket CLOB / Gamma clients and credential handling
``marketdata``   order-book collection and recording
``strategy``     trading strategies and the signal model
``risk``         position sizing, exposure limits and pre-trade guards
``execution``    brokers (paper/live) and the execution engine
``simulation``   synthetic data, backtests and performance metrics
``monitoring``   error counters and alerting
"""

__version__ = "1.0.0"

__all__ = ["__version__"]
