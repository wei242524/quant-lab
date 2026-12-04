# quant-lab Project Rules

This project is a personal fork of Vibe-Trading (HKUDS), used to quickly screen and validate trading strategies.
Top priority for every change: never make backtest results look better than they really are.

## 1. Data zones (most important)
- Screening zone: up to and including 2022-12-31. All current research may only use this period.
- Validation zone: 2023-01-01 to 2024-12-31. Do not read this data unless the user explicitly says "open validation zone".
- Holdout zone: 2025-01-01 onward. Never read this data or use it for tuning unless the user explicitly says "open holdout zone".
- Any new or modified data-loading code must enforce an end-date limit.

## 2. Trading constraints
- Crypto: long or cash only. No shorting, no leverage.
- US stocks: long only for now. Do not enable shorting without the user's approval.

## 3. No look-ahead
- Signals are computed from data available at the close of bar t and may execute no earlier than the open of bar t+1.
- Never use future data, including: centered rolling windows, normalization over the full sample, or filling gaps with future prices.

## 4. Transaction costs
- Default crypto round-trip cost is 1.0% (fees plus slippage). Never lower it without telling the user.

## 5. Money-related code must be tested
- Any change to fills, costs, position sizing, order or risk logic must add or update pytest tests.
- Run the tests before finishing and show the output. Do not claim a task is done without passing test output.

## 6. No exchange or broker connections
- During screening, do not configure or use any exchange or broker connector, and never send real orders.
- Do not modify connector or order-placement code unless the user explicitly asks.

## 7. Secrets
- Never read, print or modify any .env file, including ~/.vibe-trading/.env.
- Never hard-code API keys.

## 8. How to make changes
- Prefer adding new files over modifying upstream files, to minimise conflicts when pulling from upstream.
- For every change, explain what changed and why.
- If unsure, ask first. Do not assume.

## 9. Language
- All code, comments, docstrings, identifiers, file names, log messages and commit messages must be in English. No Chinese characters in any file.
- You may reply to the user in Chinese in chat.
