from forex_ai.macro import two_pass

MACRO_SYMBOLS = {"xau": "XAUUSD", "btc": "BTCUSD", "eur": "EURUSD"}


def normalize_macro_asset(symbol: str | None) -> str | None:
    if (symbol or "").strip().upper().removesuffix(".RAW").removesuffix("M") == "EURUSD":
        return "EURUSD"
    return two_pass.normalize_macro_asset(symbol)


def make_meteor_id(news_id: str, asset: str) -> str:
    if normalize_macro_asset(asset) == "EURUSD":
        return f"macro:{news_id}:eur"
    return two_pass.make_meteor_id(news_id, asset)
