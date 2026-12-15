"""Compara tipos de entrada, salidas y valores con 60 días de velas de 5 min (costes incluidos).
Primeros 60 % de días = ajuste; resto = comprobación. No toca el estado del bot."""
import itertools, json, time, warnings
import numpy as np, pandas as pd
warnings.filterwarnings("ignore")
import bot
US="SPY QQQ IWM AAPL NVDA TSLA MSFT AMZN META AMD GOOGL AVGO NFLX PLTR COIN MSTR MU INTC UBER CRM ORCL SMCI HOOD SOFI MRVL ARM SHOP BA JPM XOM LLY GLD SLV XLE SMH".split()
cfg=bot.cargar_config()
EU=[a["simbolo"] for a in cfg["acciones"] if a["region"] in("ES","DE","UK")]
CR="BTC/EUR ETH/EUR SOL/EUR XRP/EUR DOGE/EUR ADA/EUR LINK/EUR".split()
REG={**{s:"US" for s in US},**{a["simbolo"]:a["region"] for a in cfg["acciones"]},**{s:"CRIPTO" for s in CR}}
def datos():
    import yfinance as yf, ccxt
    r={}
    c=yf.download(" ".join(US+EU),period="60d",interval="5m",group_by="ticker",progress=False,auto_adjust=False,prepost=False)
    for s in US+EU:
        try:
            d=c[s].rename(columns=str.lower)[["open","high","low","close","volume"]].dropna(); d.index=d.index.tz_convert("UTC")
            if len(d)>500: r[s]=d.astype(float)
        except Exception as e: print("sin",s,e)
    ex=ccxt.bitvavo({"enableRateLimit":True})
    for s in CR:
        try:
            t=ex.milliseconds()-60*86400000; f=[]
            while t<ex.milliseconds()-300000:
                # Bitvavo devuelve las últimas velas del tramo: se fija también el final
                l=ex.fetch_ohlcv(s,"5m",since=t,limit=1000,params={"end":t+1000*300000}); f+=l; t+=1000*300000
            d=pd.DataFrame(f,columns=["ts","open","high","low","close","volume"]); d.ts=pd.to_datetime(d.ts,unit="ms",utc=True)
            r[s]=d.drop_duplicates("ts").set_index("ts").sort_index().astype(float)
        except Exception as e: print("sin",s,repr(e)[:200])
    return r
def prep(d,reg):
    d=d.copy(); tz={"US":"America/New_York","CRIPTO":"UTC"}.get(reg,"Europe/Madrid")
    L=d.index.tz_convert(tz); d["dia"]=L.date; d["min"]=L.hour*60+L.minute
    pc=d.close.shift(); tr=pd.concat([d.high-d.low,(d.high-pc).abs(),(d.low-pc).abs()],axis=1).max(axis=1)
    d["atr"]=tr.ewm(span=40,adjust=False).mean()
    g=d.groupby("dia"); tp=(d.high+d.low+d.close)/3
    d["vwap"]=(tp*d.volume).groupby(d.dia).cumsum()/d.volume.groupby(d.dia).cumsum().replace(0,np.nan)
    d["n"]=g.cumcount(); d["op"]=g.open.transform("first")
    d["cierre_ant"]=d.dia.map(g.close.last().shift())
    d["ema9"]=d.close.ewm(span=9,adjust=False).mean(); d["ema20"]=d.close.ewm(span=20,adjust=False).mean()
    d["emaD"]=d.close.ewm(span=390 if reg!="CRIPTO" else 1440,adjust=False).mean()
    dl=d.close.diff(); up=dl.clip(lower=0).ewm(alpha=1/14,adjust=False).mean(); dn=(-dl.clip(upper=0)).ewm(alpha=1/14,adjust=False).mean()
    d["rsi"]=100-100/(1+up/dn.replace(0,np.nan))
    d["vr"]=d.volume/d.volume.shift().rolling(20).mean()
    d["max6"]=d.high.shift().rolling(6).max(); d["max_dia"]=g.high.cummax().groupby(d.dia).shift()
    d["min3"]=d.low.rolling(3).min(); d["cambio"]=d.close/d.cierre_ant-1
    return d
def entradas(d):
    c=d.close; verde=c>d.open; ph=d.high.shift()
    E={}
    E["ruptura30"]=(c>d.max6)&(c>d.vwap)&(d.vr>1.2)
    E["max_dia"]=(c>d.max_dia)&(c>d.vwap)&(d.vr>1.2)&(d.n>=6)
    E["retroceso"]=(c>d.emaD)&(d.ema20>d.vwap)&(d.min3<=d.ema20)&(c>ph)&verde&(c>d.ema9)
    E["vwap_rebote"]=(c>d.emaD)&(d.min3<=d.vwap*1.0005)&(c>d.vwap)&(c>ph)&verde&(d.n>=12)
    E["sobreventa"]=(d.rsi.shift().rolling(3).min()<30)&(c>ph)&verde
    E["sobreventa20"]=(d.rsi.shift().rolling(3).min()<22)&(c>ph)&verde
    E["estirado_abajo"]=(d.low.rolling(3).min()<d.vwap-4*d.atr)&(c>ph)&verde
    E["fuerza_dia"]=(d.n.between(6,12))&(d.cambio>0.01)&(c>d.vwap)&(c>d.op)
    E["caida_dia"]=(d.n.between(6,12))&(d.cambio<-0.015)&(c>d.vwap)&(c>d.op)
    E["azar"]=(d.n%24==9)
    return E
def coste(reg,x=980):
    a=bot.Accion({"simbolo":"x/x" if reg=="CRIPTO" else "x","region":reg},cfg); return 2*a.comision_frac(x)+2*a.desl
def salida(d,sig,k,R,maxv,reg):
    """entrada a la apertura de la vela siguiente; stop = k·ATR·raíz(velas/12); una a la vez por valor"""
    O,H,L,C=(d[x].values for x in("open","high","low","close")); A=d.atr.values; D=d.dia.values; N=len(d); M=d["min"].values
    fin={"US":15*60+50,"CRIPTO":10**6}.get(reg,17*60+20); ult={"US":15*60,"CRIPTO":10**6}.get(reg,16*60+45)
    out=[]; libre=0
    for i in np.flatnonzero(sig.values):
        j=i+1
        if j<libre or j>=N or (reg!="CRIPTO" and (D[j]!=D[i] or M[j]>ult)) or not A[i]>0: continue
        p=O[j]; ds=k*A[i]; st=p-ds; ob=p+R*ds; m=p; e=min(j+maxv,N)-1; q=None
        for t in range(j,e+1):
            if reg!="CRIPTO" and (D[t]!=D[j]): t-=1; break
            if L[t]<=st: q=min(st,O[t]); break
            if H[t]>=ob: q=ob; break
            if reg!="CRIPTO" and M[t]>=fin: break
        if q is None: q=C[t]
        libre=t+1; out.append((D[j],M[j],q/p-1,ds/p))
    return out
def main():
    X={s:prep(d,REG[s]) for s,d in datos().items()}
    usd=sorted(X["SPY"].dia.unique()); corte=usd[int(len(usd)*.6)]; F=[]
    IDX={"US":"SPY","CRIPTO":"BTC/EUR"}
    for s,d in X.items():
        r=REG[s]
        if r not in IDX: continue
        m=X[IDX[r]].reindex(d.index).ffill()
        d["m_vwap"]=m.close>m.vwap; d["m_dia"]=m.close/m.op-1; d["m_tend"]=m.close>m.emaD
        d["fr"]=d.close/d.op-1-d.m_dia; d["sube"]=d.close/d.op-1
        for e,sig in entradas(d).items():
            if e in("azar","caida_dia","sobreventa20"): continue
            for i in np.flatnonzero(sig.values):
                pass
            fila=d.loc[sig]
            lut={(a,b):k for k,(a,b) in enumerate(zip(d.dia,d["min"]))}
            for dia,mi,b,ds in salida(d,sig,4,2,36,r):
                j=lut[(dia,mi)]-1; q=d.iloc[j]
                F.append((e,s,r,dia,q["min"],b,ds,q.m_vwap,q.m_dia,q.m_tend,q.fr,q.sube,q.vr,q.atr/q.close,q.close>q.emaD))
    F=pd.DataFrame(F,columns="ent sim reg dia min bruto ds m_vwap m_dia m_tend fr sube vr atrp tend".split())
    F["neto"]=F.bruto-F.reg.map({"US":coste("US"),"CRIPTO":coste("CRIPTO")}); F["T"]=np.where(F.dia>=corte,"comprob","ajuste")
    f=F.reg=="US"
    C={"todo":f|True,"mercado>vwap":F.m_vwap,"mercado<vwap":~F.m_vwap.astype(bool),"mercado tend alza":F.m_tend,"fuerza rel>0":F.fr>0,"fuerza rel>1%":F.fr>.01,"fuerza rel<0":F.fr<0,
       "vol alto":F.vr>2,"atr>0.3%":F.atrp>.003,"atr<0.15%":F.atrp<.0015,"primera hora":F["min"]<630,"mediodia":F["min"].between(630,839),"tarde":F["min"]>=840,
       "merc+fuerza":F.m_vwap&(F.fr>0),"merc+fuerza+tend":F.m_vwap&(F.fr>0)&F.tend&F.m_tend,"merc+fuerza1+tend":F.m_vwap&(F.fr>.01)&F.tend}
    for r in("US","CRIPTO"):
        for e in F.ent.unique():
            print("\n##",r,e)
            for n,c in C.items():
                g=F[(F.reg==r)&(F.ent==e)&c.astype(bool)]; o=[]
                for t in("ajuste","comprob"):
                    h=g[g["T"]==t]; 
                    # error típico agrupando por día (las señales de un día van juntas)
                    z=h.groupby("dia").neto.mean(); o.append(f"{t} n={len(h):4d} bruto {100*h.bruto.mean():+.3f} neto {100*h.neto.mean():+.3f} ±{100*z.std()/max(len(z),1)**.5:.3f} ac {100*(h.neto>0).mean():.0f}%")
                print(f"{n:18}"," | ".join(o))
main()
