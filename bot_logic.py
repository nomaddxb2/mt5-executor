"""Pure BTCUSDm martingale-recovery + trend/momentum side analysis (no MT5)."""
def _ema(vals,n):
    if not vals: return 0.0
    k=2/(n+1); e=float(vals[0])
    for v in vals[1:]: e=float(v)*k+e*(1-k)
    return e
def analyze_side(closes):
    """Trend/momentum: EMA9 vs EMA21, 10-bar momentum, RSI14. Returns side+score."""
    c=[float(x) for x in (closes or []) if x]
    if len(c)<22: return {'side':'buy','score':0,'reason':'insufficient_data_default_buy','emaFast':round(_ema(c,9),2) if c else 0,'emaSlow':round(_ema(c,21),2) if c else 0,'momentumPct':0,'rsi':50}
    fast,slow=_ema(c,9),_ema(c,21)
    mom=(c[-1]/c[-11]-1)*100 if len(c)>10 and c[-11] else 0
    gains=[];losses=[]
    for i in range(-14,0):
        d=c[i]-c[i-1]; gains.append(max(d,0)); losses.append(max(-d,0))
    ag=sum(gains)/14; al=sum(losses)/14
    rsi=100 if al==0 else 100-100/(1+ag/al)
    score=0
    score+=2 if fast>slow else -2
    score+=2 if mom>0.15 else (-2 if mom<-0.15 else (1 if mom>0 else -1 if mom<0 else 0))
    score+=1 if 55<rsi<75 else (-1 if 25<rsi<45 else 0)
    # overbought/oversold guard
    if rsi>=80: score-=2
    if rsi<=20: score+=2
    return {'side':'buy' if score>=0 else 'sell','score':score,'reason':'trend_momentum','emaFast':round(fast,2),'emaSlow':round(slow,2),'momentumPct':round(mom,3),'rsi':round(rsi,1)}
def target_for_level_lot(level_lot, base_lot=0.01, target_per_base=0.25):
    return round((float(level_lot)/float(base_lot))*float(target_per_base), 2)
def decide(positions, price, config, state=None, realized_today=0.0, closes=None):
    cfg=config or {}; st=state or {}
    base=float(cfg.get('baseLot') or 0.01); max_levels=int(cfg.get('maxLevels') or 6)
    max_lot=float(cfg.get('maxLot') or 0.32); step=float(cfg.get('gridStepUsd') or 250)
    daily=float(cfg.get('dailyLossLimitUsd') or 25); daily_target=float(cfg.get('dailyTargetProfitUsd') or 0); side=str(cfg.get('side') or 'auto').lower()
    pos=sorted(positions or [], key=lambda p:p.get('time') or 0)
    profit=sum(float(p.get('profit') or 0) for p in pos)
    if cfg.get('command')=='close_basket':
        return {'action':'close_basket' if pos else 'none','reason':'stop','commandAck':'close_basket','disableBot':True,'profit':profit,'level':len(pos)}
    if not cfg.get('enabled'):
        return {'action':'none','reason':'disabled','profit':profit,'level':len(pos)}
    if daily_target>0 and realized_today+profit >= daily_target:
        return {'action':'close_basket' if pos else 'none','reason':'daily_target_reached','disableBot':True,'profit':profit,'level':len(pos),'realizedToday':realized_today,'dailyTarget':daily_target}
    if realized_today+profit <= -abs(daily):
        return {'action':'close_basket' if pos else 'none','reason':'daily_loss_stop','disableBot':True,'profit':profit,'level':len(pos)}
    if not pos:
        analysis=analyze_side(closes)
        chosen=side if side in ('buy','sell') else analysis['side']
        return {'action':'open','side':chosen,'volume':base,'reason':'base_'+chosen,'profit':0,'level':0,'target':target_for_level_lot(base,base,float(cfg.get('targetPerBaseLot') or 0.25)),'analysis':analysis}
    last_lot=float(pos[-1].get('volume') or base)
    target=target_for_level_lot(last_lot,base,float(cfg.get('targetPerBaseLot') or 0.25))
    if profit>=target:
        return {'action':'close_basket','reason':'target','profit':profit,'level':len(pos),'target':target}
    total_vol=sum(float(p.get('volume') or 0) for p in pos)
    avg=sum(float(p.get('priceOpen') or 0)*float(p.get('volume') or 0) for p in pos)/total_vol if total_vol else price
    is_buy=str(pos[0].get('type') or 'buy').lower() in ('buy','0')
    last_price=float(pos[-1].get('priceOpen') or avg)
    adverse=(last_price-price) if is_buy else (price-last_price)
    if len(pos)<max_levels and adverse>=step:
        nxt=round(last_lot*2,2)
        if nxt<=max_lot:
            return {'action':'open','side':'buy' if is_buy else 'sell','volume':nxt,'reason':'recovery','profit':profit,'level':len(pos),'target':target,'adverseUsd':adverse}
        return {'action':'none','reason':'max_lot','profit':profit,'level':len(pos),'target':target}
    return {'action':'none','reason':'waiting','profit':profit,'level':len(pos),'target':target,'adverseUsd':adverse}
