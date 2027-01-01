import json, math, os, time, urllib.parse, urllib.request, urllib.error

BASE = "https://data-api.binance.vision"
INTERVAL = "5m"
MAX_SYMBOLS = 100
MIN_QUOTE_VOLUME = 1_000_000
STATE_FILE = "scanner_state.json"
COOLDOWN = 3600
TOKEN = "".join(os.getenv("TELEGRAM_TOKEN", "").split())
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
STABLE = {"USDT","USDC","BUSD","FDUSD","TUSD","USDP","DAI","USDE","USD1","USDS","UST","USTC","EUR"}
LEV_SUFFIX = ("UP","DOWN","BULL","BEAR")

def api(path, params=None):
    url = BASE + path + (("?" + urllib.parse.urlencode(params or {})) if params else "")
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent":"EyalCryptoRadar-Spot/1.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            body=e.read().decode(errors="replace")
            if e.code == 429 or e.code >= 500:
                time.sleep(2*(attempt+1)); continue
            raise RuntimeError(f"Binance HTTP {e.code}: {body[:250]}")
        except Exception:
            if attempt == 2: raise
            time.sleep(2)
    raise RuntimeError("Binance Spot API unavailable")

def send(text):
    if not TOKEN or not CHAT_ID:
        raise RuntimeError("Telegram secrets missing")
    data=urllib.parse.urlencode({"chat_id":CHAT_ID,"text":text}).encode()
    req=urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/sendMessage",data=data)
    with urllib.request.urlopen(req,timeout=20) as r:
        result=json.loads(r.read().decode())
    if not result.get("ok"): raise RuntimeError(f"Telegram send failed: {result}")
    print("Telegram message sent")

def ema(v,n):
    if len(v)<n:return None
    x=sum(v[:n])/n; k=2/(n+1)
    for z in v[n:]: x += (z-x)*k
    return x

def rsi(v,n=14):
    d=[v[i]-v[i-1] for i in range(len(v)-n,len(v))]
    g=sum(max(x,0) for x in d)/n; l=sum(max(-x,0) for x in d)/n
    return 100.0 if l==0 else 100-100/(1+g/l)

def atr(c,n=14):
    tr=[]
    for i in range(len(c)-n,len(c)):
        h,l,pc=float(c[i][2]),float(c[i][3]),float(c[i-1][4])
        tr.append(max(h-l,abs(h-pc),abs(l-pc)))
    return sum(tr)/len(tr)

def fmt(x): return f"{x:.8g}"

def candidates():
    info=api("/api/v3/exchangeInfo")
    allowed=set()
    for s in info.get("symbols",[]):
        base=s.get("baseAsset","")
        if s.get("status")=="TRADING" and s.get("isSpotTradingAllowed") and s.get("quoteAsset")=="USDT" and base not in STABLE and not base.endswith(LEV_SUFFIX):
            allowed.add(s["symbol"])
    out=[]
    for t in api("/api/v3/ticker/24hr"):
        if t.get("symbol") in allowed and float(t.get("quoteVolume",0))>=MIN_QUOTE_VOLUME:
            out.append(t)
    return sorted(out,key=lambda x:float(x["quoteVolume"]),reverse=True)[:MAX_SYMBOLS]

def analyze(t):
    sym=t["symbol"]
    c=api("/api/v3/klines",{"symbol":sym,"interval":INTERVAL,"limit":80})[:-1]
    if len(c)<55:return None
    # Higher-timeframe confirmation: 15m trend must agree with the LONG.
    trend=api("/api/v3/klines",{"symbol":sym,"interval":"15m","limit":80})[:-1]
    if len(trend)<55:return None
    trend_closes=[float(x[4]) for x in trend]
    trend_e20,trend_e50=ema(trend_closes[-60:],20),ema(trend_closes[-60:],50)
    if trend_e20 is None or trend_e50 is None or not (trend_e20>trend_e50 and trend_closes[-1]>trend_e20):return None
    closes=[float(x[4]) for x in c]
    close=closes[-1]; last=c[-1]
    prev=c[-21:-1]
    resistance=max(float(x[2]) for x in prev)
    support=min(float(x[3]) for x in prev)
    avgv=sum(float(x[7]) for x in prev)/len(prev)
    vol=float(last[7])/avgv if avgv else 0
    e20,e50=ema(closes[-60:],20),ema(closes[-60:],50)
    strength=rsi(closes); volatility=atr(c)
    if None in (e20,e50,strength,volatility) or volatility<=0:return None
    price=float(t["lastPrice"])
    if not (e20>e50 and close>e20 and 50<=strength<=72):return None
    confirmed=close>resistance and vol>=1.5 and close<=resistance*1.01
    distance=max(0,(resistance-close)/resistance*100)
    early=close<=resistance and distance<=0.60 and vol>=1.15 and price<=resistance*1.01
    if not (confirmed or early):return None
    stop=max(support-0.25*volatility,price-1.5*volatility)
    if stop<=0 or stop>=price or (price-stop)/price*100>3:return None
    risk=price-stop
    score=40+(20 if 50<=strength<=68 else 0)+(20 if vol>=1.5 else 10)+(20 if confirmed else 10)
    return {"stage":"CONFIRMED" if confirmed else "EARLY","entry":price,"stop":stop,
            "tp1":price+2*risk,"tp2":price+3*risk,"rsi":strength,"volume":vol,
            "resistance":resistance,"score":min(score,100),"candle":int(last[6])}

def main():
    print("EYAL CRYPTO RADAR - BINANCE SPOT ONLY")
    try:
        with open(STATE_FILE,encoding="utf-8") as f: state=json.load(f)
    except (OSError,ValueError): state={}
    items=candidates()
    print(f"Eligible Binance Spot USDT pairs: {len(items)}")
    sent=checked=errors=0
    for t in items:
        try:
            checked+=1
            s=analyze(t)
            if not s: continue
            key=t["symbol"]+"|LONG|"+s["stage"]
            if time.time()-float(state.get(key,0))<COOLDOWN: continue
            stage="פריצה מאושרת בנר סגור" if s["stage"]=="CONFIRMED" else "איתות מוקדם – התקרבות להתנגדות"
            msg=("🚨 EYAL CRYPTO RADAR – BINANCE SPOT\\n"
                 "━━━━━━━━━━━━━━\\n"
                 f"🪙 צמד: {t['symbol']}\\n📊 כיוון: LONG – קנייה בשוק Spot\\n"
                 f"📍 מצב: {stage}\\n🕒 מגמה מאשרת: 15 דקות\\n💰 מחיר כניסה משוער: {fmt(s['entry'])}\\n"
                 f"🛑 סטופ לוס: {fmt(s['stop'])}\\n🎯 יעד 1 (1:2): {fmt(s['tp1'])}\\n"
                 f"🎯 יעד 2 (1:3): {fmt(s['tp2'])}\\n💪 ציון טכני: {s['score']}/100\\n"
                 f"📈 RSI: {s['rsi']:.1f}\\n📊 מחזור: פי {s['volume']:.2f} מהממוצע\\n"
                 f"📍 התנגדות למעקב: {fmt(s['resistance'])}\\n"
                 "⚖️ איתות Spot ללא מינוף | אין פתיחת עסקאות אוטומטית\\n"
                 "🔎 אפשר לבחון גם LONG ב-Binance Futures במינוף X10, אך איתות זה מבוסס Spot בלבד ואינו אישור כניסה לחוזים.\\n"
                 "לפני כניסה ב-Futures יש לוודא שהחוזה זמין ושמגמת 5 ו-15 דקות בחוזים תומכת ב-LONG.\\n"
                 "⚠️ מינוף X10 מגדיל גם הפסדים ועלול להביא לחיסול הפוזיציה. יש לבדוק מחיר, נזילות, סטופ ומרחק חיסול.")
            send(msg); state[key]=time.time()
            with open(STATE_FILE,"w",encoding="utf-8") as f: json.dump(state,f,ensure_ascii=False)
            sent+=1
        except Exception as e:
            errors+=1; print(f"ERROR {t.get('symbol')}: {e}")
        time.sleep(0.12)
    print(f"SCAN FINISHED | market=BINANCE_SPOT | checked={checked} | sent={sent} | errors={errors}")

if __name__=="__main__": main()
