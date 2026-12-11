#!/usr/bin/env python3
"""Explicit capability test for the approved H1 Vision model.

Three known synthetic charts; no broker I/O, no file writes, no D3 orders.
Requires configured and allowlisted H1 Vision endpoint. Prints only aggregate
accuracy, latency and status; never image bytes, auth or raw model responses.
"""
from __future__ import annotations

import json
import math
import time
from datetime import datetime,timedelta,timezone

from forex_ai.market.h1_chart_image import render_h1_png
from forex_ai.market.h1_vision import OllamaVision,VisionUnavailable
from forex_ai.strategy.contracts import Candle


def fixture(direction:str)->list[Candle]:
    if direction not in ("UPTREND","DOWNTREND","SIDEWAY"):
        raise ValueError("INVALID_FIXTURE")
    base=datetime(2026,10,1,tzinfo=timezone.utc)
    out=[]
    for i in range(96):
        close=(110+i*.43 if direction=="UPTREND" else
               150-i*.43 if direction=="DOWNTREND" else
               130+1.1*math.sin(i*.48))
        open_price=(close-.25 if direction=="UPTREND" else
                    close+.25 if direction=="DOWNTREND" else
                    close-.15*math.sin(i*.55))
        out.append(Candle(time_utc=base+timedelta(hours=i),open=open_price,
                          high=max(close,open_price)+.32,
                          low=min(close,open_price)-.32,
                          close=close,volume=100+i%7))
    return out


def main()->int:
    try: provider=OllamaVision.from_environment()
    except VisionUnavailable:
        print(json.dumps({"status":"VISION_NOT_CONFIGURED","passed":0,"total":3}))
        return 2
    outcomes=[]
    for label in ("UPTREND","DOWNTREND","SIDEWAY"):
        candles=fixture(label)
        png=render_h1_png(candles)
        started=time.monotonic()
        try:
            answer=provider.analyze(png,symbol="BTCUSDm",
                closed_bar_utc=(candles[-1].time_utc+timedelta(hours=1)).isoformat(),
                forming=False)
            outcomes.append({"expected":label,"actual":answer["trend"],
                "valid":True,"match":answer["trend"]==label,
                "latency_ms":int((time.monotonic()-started)*1000)})
        except VisionUnavailable:
            outcomes.append({"expected":label,"actual":"UNAVAILABLE",
                             "valid":False,"match":False,
                             "latency_ms":int((time.monotonic()-started)*1000)})
            break
    valid=sum(x["valid"] for x in outcomes)
    matched=sum(x["match"] for x in outcomes)
    passed=valid==3 and matched>=2
    print(json.dumps({"status":"PASS" if passed else "NOT_VERIFIED",
                      "valid":valid,"matched":matched,"total":3,
                      "latency_ms":[x["latency_ms"] for x in outcomes],
                      "results":[{k:x[k] for k in ("expected","actual")} for x in outcomes]}))
    return 0 if passed else 1


if __name__=="__main__":
    raise SystemExit(main())
