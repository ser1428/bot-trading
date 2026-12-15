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
    t0=time.time(); X={s:prep(d,REG[s]) for s,d in datos().items()}
    print("datos",len(X),{s:len(d) for s,d in X.items()},round(time.time()-t0)); dias=sorted({x for s,d in X.items() if REG[s]=="US" for x in d.dia.unique()})
    corte=dias[int(len(dias)*.6)]; print("dias",dias[0],dias[-1],"corte",corte)
    ent={s:entradas(d) for s,d in X.items()}; F=[]
    for k,R,mv in itertools.product((3,6),(1,2,4),(24,78)):
        for s,d in X.items():
            for e,sig in ent[s].items():
                for dia,mi,b,ds in salida(d,sig,k,R,mv,REG[s]): F.append((e,s,REG[s],k,R,mv,dia,mi,b,ds))
    F=pd.DataFrame(F,columns="ent sim reg k R mv dia min bruto ds".split()); F["neto"]=F.bruto-F.reg.map({r:coste(r) for r in F.reg.unique()})
    print("coste ida y vuelta %",{r:round(100*coste(r),3) for r in F.reg.unique()})
    F["test"]=F.dia>=corte
    G=F.groupby(["reg","ent","k","R","mv","test"]).agg(n=("neto","size"),bruto=("bruto","mean"),neto=("neto","mean"),sd=("neto","std"),ac=("neto",lambda x:(x>0).mean())).unstack("test")
    pd.set_option("display.width",250,"display.max_rows",2000,"display.max_columns",30)
    T=pd.DataFrame({f"{c}{'_T' if t else ''}":G[c][t] for c in("n","bruto","neto","ac") for t in(False,True)})
    for c in T: T[c]=(T[c]*100).round(3) if c[:2] in("br","ne","ac") else T[c]
    for r,g in T.groupby(level=0):
        g=g.droplevel(0).sort_values("neto",ascending=False); print("\n#####",r); print(g.head(22)); print("azar:"); print(g.loc[["azar"]].head(12))
    us=F[(F.k==6)&(F.R==2)&(F.mv==78)]; print(us.groupby(["reg","sim"]).bruto.mean().mul(100).round(2).to_string())
main()
