"""Dependency-free broker H1 candlestick PNG; never draws invented candles."""
from __future__ import annotations

import hashlib
import json
import math
import struct
import zlib
from collections.abc import Sequence

from forex_ai.strategy.contracts import Candle

WIDTH, HEIGHT = 960, 540
GRID = (26, 51, 64)
GREEN, RED, FORMING = (35, 214, 161), (238, 95, 111), (240, 193, 82)


def _png_chunk(name: bytes, data: bytes) -> bytes:
    return (struct.pack(">I",len(data))+name+data+
            struct.pack(">I",zlib.crc32(name+data)&0xffffffff))


def render_h1_png(closed: Sequence[Candle], current: Candle | None = None) -> bytes:
    """Up to 96 broker-derived OHLC candles, forming candle visibly amber."""
    if len(closed) < 40:
        raise ValueError("INSUFFICIENT_H1_CANDLES")
    candles = list(closed[-96:])
    if current is not None:
        if current.time_utc <= candles[-1].time_utc:
            raise ValueError("FORMING_CANDLE_NOT_NEWER")
        candles.append(current)
    times = [c.time_utc for c in candles]
    if times != sorted(set(times)):
        raise ValueError("NON_MONOTONIC_H1_CANDLES")
    low = min(c.low for c in candles)
    high = max(c.high for c in candles)
    if not math.isfinite(low) or not math.isfinite(high) or high <= low:
        raise ValueError("INVALID_H1_PRICE_RANGE")
    pad = (high-low)*.045
    low-=pad;high+=pad
    left,right,top,bottom = 56,WIDTH-35,36,HEIGHT-67
    image=bytearray(bytes((5,13,22))*WIDTH*HEIGHT)

    def point(x:int,y:int,rgb:tuple[int,int,int]):
        if 0<=x<WIDTH and 0<=y<HEIGHT:
            p=(y*WIDTH+x)*3
            image[p:p+3]=bytes(rgb)

    def line(x0:int,y0:int,x1:int,y1:int,color,*,dash=False):
        dx=abs(x1-x0);dy=-abs(y1-y0)
        sx=1 if x0<x1 else -1
        sy=1 if y0<y1 else -1
        err=dx+dy;count=0
        while True:
            if not dash or count%6<3:point(x0,y0,color)
            if x0==x1 and y0==y1:break
            e=2*err
            if e>=dy:err+=dy;x0+=sx
            if e<=dx:err+=dx;y0+=sy
            count+=1

    def rect(x0,y0,x1,y1,color):
        for y in range(max(0,min(y0,y1)),min(HEIGHT,max(y0,y1)+1)):
            offset=(y*WIDTH+max(0,min(x0,x1)))*3
            n=max(0,min(WIDTH,max(x0,x1)+1)-max(0,min(x0,x1)))
            image[offset:offset+n*3]=bytes(color)*n

    for i in range(6):
        yy=top+round((bottom-top)*i/5)
        line(left,yy,right,yy,GRID)
    for i in range(7):
        xx=left+round((right-left)*i/6)
        line(xx,top,xx,bottom,GRID)

    def yy(price):return top+round((high-price)/(high-low)*(bottom-top))
    step=(right-left)/len(candles)
    for i,c in enumerate(candles):
        x=round(left+(i+.5)*step)
        forming=current is not None and i==len(candles)-1
        col=FORMING if forming else GREEN if c.close>=c.open else RED
        line(x,yy(c.high),x,yy(c.low),col,dash=forming)
        o,h=yy(c.open),yy(c.close)
        half=max(2,int(step*.32))
        rect(x-half,min(o,h),x+half,max(o,h),col)
        if o==h:line(x-half,o,x+half,o,col)
    line(left,bottom,right,bottom,(81,115,131))
    # A small, stable gold marker identifies a non-closed candle unambiguously.
    if current is not None:rect(WIDTH-29,13,WIDTH-14,22,FORMING)
    rows=b"".join(b"\x00"+image[i*WIDTH*3:(i+1)*WIDTH*3]
                  for i in range(HEIGHT))
    ihdr=struct.pack(">IIBBBBB",WIDTH,HEIGHT,8,2,0,0,0)
    return (b"\x89PNG\r\n\x1a\n"+_png_chunk(b"IHDR",ihdr)+
            _png_chunk(b"IDAT",zlib.compress(rows,6))+
            _png_chunk(b"IEND",b""))


def chart_fingerprint(closed: Sequence[Candle], current: Candle | None) -> str:
    records=[(c.time_utc.isoformat(),c.open,c.high,c.low,c.close,c.volume)
             for c in list(closed[-96:])+([current] if current else [])]
    return hashlib.sha256(json.dumps(records,separators=(",",":")).encode()).hexdigest()
