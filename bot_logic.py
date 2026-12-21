"""Pure BTCUSDm martingale-recovery + trend/momentum side analysis (no MT5)."""
import math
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
    return {'side':('buy' if score>0 else 'sell' if score<0 else 'buy' if mom>0 or (mom==0 and fast>=slow) else 'sell'),'score':score,'reason':'trend_momentum','emaFast':round(fast,2),'emaSlow':round(slow,2),'momentumPct':round(mom,3),'rsi':round(rsi,1)}
def target_for_level_lot(level_lot, base_lot=0.04, target_per_base=0.25):
    return round((float(level_lot)/float(base_lot))*float(target_per_base), 2)
def basket_target(positions, base_lot=0.04, target_per_base=0.25):
    # Sum of every open lot's target: 0.04+0.08=$0.75, +0.16=$1.75, +0.32=$3.75
    return round(sum(target_for_level_lot(float(p.get('volume') or 0),base_lot,target_per_base) for p in (positions or [])),2)
def grid_step(closes, cfg_step=None, price=None):
    # Volatility-adaptive recovery spacing. Price-relative clamp so the same
    # logic works on BTCUSD(*) (~$50-$125 at 90k) and XAUUSD(*) (~$1.4-$3.6
    # at 2600): 0.055%-0.14% of price, 0.75x ATR14 of closes.
    c=[float(x) for x in (closes or []) if x]
    px=float(price or (c[-1] if c else 0) or 0)
    lo,hi=(px*0.00055,px*0.0014) if px else (50.0,125.0)
    if len(c)>=15:
        diffs=[abs(c[i]-c[i-1]) for i in range(len(c)-14,len(c))]
        atr=sum(diffs)/len(diffs)
        return round(max(lo,min(hi,0.75*atr)),4 if px and px<10000 else 2)
    return round((lo+hi)/2,4) if px else 100.0
def _scale(price):
    # BTC-dollar step sizes -> pair price scale (XAU ~0.029 at 2600).
    return max(0.01,min(2.0,float(price or 90000)/90000.0))
def decide(positions, price, config, state=None, realized_today=0.0, closes=None):
    cfg=config or {}; st=state or {}
    base=0.04; max_levels=4
    max_lot=0.32; step=grid_step(closes,cfg.get('gridStepUsd'),price)
    daily=float(cfg.get('dailyLossLimitUsd') or 25); daily_target=float(cfg.get('dailyTargetProfitUsd') or 0); side=str(cfg.get('side') or 'auto').lower()
    pos=sorted(positions or [], key=lambda p:p.get('time') or 0)
    profit=sum(float(p.get('profit') or 0) for p in pos)
    if cfg.get('command')=='close_basket':
        return {'action':'close_basket' if pos else 'none','reason':'stop','commandAck':'close_basket','disableBot':True,'profit':profit,'level':len(pos)}
    if not cfg.get('enabled'):
        return {'action':'none','reason':'disabled','profit':profit,'level':len(pos)}
    _base=cfg.get('sessionBaselineRealized'); realized_session=(realized_today-float(_base)) if _base is not None else realized_today
    if daily_target>0 and realized_session+profit >= daily_target:
        return {'action':'close_basket' if pos else 'none','reason':'daily_target_reached','disableBot':True,'profit':profit,'level':len(pos),'realizedToday':realized_today,'realizedSession':round(realized_session,2),'dailyTarget':daily_target}
    if realized_session+profit <= -abs(daily):
        return {'action':'close_basket' if pos else 'none','reason':'daily_loss_stop','disableBot':True,'profit':profit,'level':len(pos)}
    if not pos:
        analysis=analyze_side(closes)
        # trail reset fields merged below via return
        chosen=side if side in ('buy','sell') else analysis['side']
        return {'action':'open','side':chosen,'volume':base,'reason':'base_'+chosen,'profit':0,'level':0,'target':target_for_level_lot(base,base,float(cfg.get('targetPerBaseLot') or 0.25)),'analysis':analysis,'trailActive':False,'trailBasketKey':None,'trailPeak':0,'trailFloor':0,'trailTrigger':None,'trailSlPrice':None}
    last_lot=float(pos[-1].get('volume') or base)
    target=basket_target(pos,base,float(cfg.get('targetPerBaseLot') or 0.25))
    # --- Trailing profit lock: never close below required basket target ---
    # Once profit reaches target, trail instead of closing: floor starts at
    # target and only rises (peak minus giveback). Close trigger sits a small
    # buffer above floor so realised close aims >= required target.
    basket_key='-'.join(str(p.get('ticket') or p.get('time') or '') for p in pos)
    same_basket = st.get('trailBasketKey')==basket_key and st.get('trailActive')
    prev_peak=float(st.get('trailPeak') or 0) if same_basket else 0.0
    prev_floor=float(st.get('trailFloor') or 0) if same_basket else 0.0
    trail_state={'trailActive':bool(same_basket),'trailBasketKey':basket_key if same_basket else None,'trailPeak':prev_peak,'trailFloor':prev_floor,'trailTrigger':round(prev_floor+0.03,2) if same_basket else None,'trailSlPrice':st.get('trailSlPrice') if same_basket else None}
    if profit>=target:
        peak=max(prev_peak,profit)
        giveback=max(0.10,0.30*max(0.0,peak-target))
        floor=max(target,prev_floor,math.ceil((peak-giveback)*100-1e-9)/100)
        trigger=round(floor+0.03,2)
        total_vol_t=sum(float(p.get('volume') or 0) for p in pos)
        avg_t=sum(float(p.get('priceOpen') or 0)*float(p.get('volume') or 0) for p in pos)/total_vol_t if total_vol_t else price
        is_buy_t=str(pos[0].get('type') or 'buy').lower() in ('buy','0')
        contract=float(cfg.get('_contractSize') or 1)
        # Same SL price on every position => basket profit at SL ~= floor.
        sl_price=round(avg_t + (floor/(total_vol_t*contract) if is_buy_t else -floor/(total_vol_t*contract)),5) if total_vol_t and contract else None
        trail={'trailActive':True,'trailBasketKey':basket_key,'trailPeak':round(peak,2),'trailFloor':round(floor,2),'trailTrigger':trigger,'trailSlPrice':sl_price,'target':target,'profit':profit,'level':len(pos)}
        if not same_basket:
            # First touch of target: give momentum at least one cycle.
            return dict(action='none',reason='trailing',**trail)
        if profit<=trigger:
            return dict(action='close_basket',reason='trailing_target',**trail)
        return dict(action='none',reason='trailing',**trail)
    total_vol=sum(float(p.get('volume') or 0) for p in pos)
    avg=sum(float(p.get('priceOpen') or 0)*float(p.get('volume') or 0) for p in pos)/total_vol if total_vol else price
    is_buy=str(pos[0].get('type') or 'buy').lower() in ('buy','0')
    last_price=float(pos[-1].get('priceOpen') or avg)
    adverse=(last_price-price) if is_buy else (price-last_price)
    if len(pos)<max_levels and adverse>=step:
        nxt=round(max(base,last_lot*2),2)
        if nxt<=max_lot:
            return {'action':'open','side':'buy' if is_buy else 'sell','volume':nxt,'reason':'recovery','profit':profit,'level':len(pos),'target':target,'adverseUsd':adverse,'gridStepUsd':step,**trail_state}
        return {'action':'none','reason':'max_lot','profit':profit,'level':len(pos),'target':target,**trail_state}
    return {'action':'none','reason':'waiting','profit':profit,'level':len(pos),'target':target,'adverseUsd':adverse,'gridStepUsd':step,**trail_state}

def decide_bot2(positions, price, config, state=None, realized_today=0.0, closes=None):
    """BOT 2 Daric-style scalp (inferred): fixed 0.01, up to 4 trades,
    both sides allowed, fast small basket profit, no lot doubling.
    Evidence: Axiom SMC both buy/sell, Number of trades=4, target stop;
    Lightning BTC fixed 0.01. Exact Daric logic is not public."""
    cfg=config or {}
    pos=sorted(positions or [], key=lambda p:p.get('time') or 0)
    profit=sum(float(p.get('profit') or 0) for p in pos)
    if cfg.get('command')=='close_basket':
        return {'action':'close_basket' if pos else 'none','reason':'stop','commandAck':'close_basket','disableBot':True,'profit':profit,'level':len(pos),'botModel':'bot2'}
    if not cfg.get('enabled'):
        return {'action':'none','reason':'disabled','profit':profit,'level':len(pos),'botModel':'bot2'}
    _b=cfg.get('sessionBaselineRealized'); realized_session=(realized_today-float(_b)) if _b is not None else realized_today
    target_s=float(cfg.get('dailyTargetProfitUsd') or 0); sl=float(cfg.get('dailyLossLimitUsd') or 25)
    if target_s>0 and realized_session+profit>=target_s:
        return {'action':'close_basket' if pos else 'none','reason':'daily_target_reached','disableBot':True,'profit':profit,'level':len(pos),'realizedSession':round(realized_session,2),'botModel':'bot2'}
    if realized_session+profit<=-abs(sl):
        return {'action':'close_basket' if pos else 'none','reason':'daily_loss_stop','disableBot':True,'profit':profit,'level':len(pos),'botModel':'bot2'}
    analysis=analyze_side(closes); side=str(cfg.get('side') or 'auto').lower()
    chosen=side if side in ('buy','sell') else analysis['side']
    basket_tp=round(0.25+0.10*max(0,len(pos)-1),2) if pos else 0.25
    if pos and profit>=basket_tp:
        return {'action':'close_basket','reason':'target','profit':profit,'level':len(pos),'target':basket_tp,'analysis':analysis,'botModel':'bot2'}
    if not pos:
        return {'action':'open','side':chosen,'volume':0.01,'reason':'bot2_scalp_'+chosen,'profit':0,'level':0,'target':0.25,'analysis':analysis,'botModel':'bot2'}
    if len(pos)<4:
        last=pos[-1]; is_buy=str(last.get('type') or 'buy').lower() in ('buy','0')
        last_price=float(last.get('priceOpen') or price)
        adverse=(last_price-price) if is_buy else (price-last_price)
        _sc=_scale(price); step=max(35.0*_sc,min(75.0*_sc,grid_step(closes,price=price)*0.6))
        if adverse>=step:
            # Strong flip => hedge opposite (Daric both-side); else add fixed lot.
            flip = side=='auto' and abs(analysis.get('score') or 0)>=4 and analysis['side']!=('buy' if is_buy else 'sell')
            nxt_side=analysis['side'] if flip else ('buy' if is_buy else 'sell')
            return {'action':'open','side':nxt_side,'volume':0.01,'reason':'bot2_hedge' if flip else 'bot2_add','profit':profit,'level':len(pos),'target':basket_tp,'adverseUsd':adverse,'gridStepUsd':round(step,2),'analysis':analysis,'botModel':'bot2'}
    return {'action':'none','reason':'waiting','profit':profit,'level':len(pos),'target':basket_tp,'analysis':analysis,'botModel':'bot2'}

# --- Additional Daric-research models (style adaptations, exact logic not public) ---
MODELS={
 'bot1':{'magic':770001,'label':'BOT 1 Kagujje recovery'},
 'bot2':{'magic':770002,'label':'BOT 2 Daric-style scalp'},
 'axiom':{'magic':770003,'label':'Axiom AI Scalper style'},
 'm27':{'magic':770004,'label':'M27 style'},
 'lightning':{'magic':770005,'label':'Lightning Scalper style'},
 'rr13':{'magic':770006,'label':'1:3 RR Martingale'},
}
def _decide_style(positions,price,config,realized_today,closes,model,lot,max_trades,base_tp,extra_tp,step_lo,step_hi,flip_score,min_score=0):
    cfg=config or {}; pos=sorted(positions or [],key=lambda p:p.get('time') or 0)
    profit=sum(float(p.get('profit') or 0) for p in pos)
    if cfg.get('command')=='close_basket':
        return {'action':'close_basket' if pos else 'none','reason':'stop','commandAck':'close_basket','disableBot':True,'profit':profit,'level':len(pos),'botModel':model}
    if not cfg.get('enabled'):
        return {'action':'none','reason':'disabled','profit':profit,'level':len(pos),'botModel':model}
    _b=cfg.get('sessionBaselineRealized'); rs=(realized_today-float(_b)) if _b is not None else realized_today
    tgt=float(cfg.get('dailyTargetProfitUsd') or 0); sl=float(cfg.get('dailyLossLimitUsd') or 25)
    if tgt>0 and rs+profit>=tgt:
        return {'action':'close_basket' if pos else 'none','reason':'daily_target_reached','disableBot':True,'profit':profit,'level':len(pos),'realizedSession':round(rs,2),'botModel':model}
    if rs+profit<=-abs(sl):
        return {'action':'close_basket' if pos else 'none','reason':'daily_loss_stop','disableBot':True,'profit':profit,'level':len(pos),'botModel':model}
    analysis=analyze_side(closes); side=str(cfg.get('side') or 'auto').lower()
    chosen=side if side in ('buy','sell') else analysis['side']
    basket_tp=round(base_tp+extra_tp*max(0,len(pos)-1),2) if pos else base_tp
    if pos and profit>=basket_tp:
        return {'action':'close_basket','reason':'target','profit':profit,'level':len(pos),'target':basket_tp,'analysis':analysis,'botModel':model}
    if not pos:
        if side=='auto' and (abs(analysis.get('score') or 0)<min_score or (model=='lightning' and abs(analysis.get('momentumPct') or 0)<0.15)):
            return {'action':'none','reason':'waiting_signal','profit':0,'level':0,'target':base_tp,'analysis':analysis,'botModel':model}
        return {'action':'open','side':chosen,'volume':lot,'reason':model+'_'+chosen,'profit':0,'level':0,'target':base_tp,'analysis':analysis,'botModel':model}
    if len(pos)<max_trades:
        last=pos[-1]; is_buy=str(last.get('type') or 'buy').lower() in ('buy','0')
        last_price=float(last.get('priceOpen') or price)
        adverse=(last_price-price) if is_buy else (price-last_price)
        _sc=_scale(price); step=max(step_lo*_sc,min(step_hi*_sc,grid_step(closes,price=price)*(step_hi/125.0)))
        if adverse>=step:
            flip=side=='auto' and abs(analysis.get('score') or 0)>=flip_score and analysis['side']!=('buy' if is_buy else 'sell')
            nxt=analysis['side'] if flip else ('buy' if is_buy else 'sell')
            return {'action':'open','side':nxt,'volume':lot,'reason':model+('_hedge' if flip else '_add'),'profit':profit,'level':len(pos),'target':basket_tp,'adverseUsd':adverse,'gridStepUsd':round(step,2),'analysis':analysis,'botModel':model}
    return {'action':'none','reason':'waiting','profit':profit,'level':len(pos),'target':basket_tp,'analysis':analysis,'botModel':model}

def decide_axiom(positions,price,config,state=None,realized_today=0.0,closes=None):
    """Axiom AI Scalper style: SMC both-side fast scalp, fixed 0.01, max 4,
    tight adds, hedge on flip, small basket TP."""
    return _decide_style(positions,price,config,realized_today,closes,'axiom',0.01,4,0.20,0.05,25,50,3)
def decide_m27(positions,price,config,state=None,realized_today=0.0,closes=None):
    """M27 style: price-level grid, fixed 0.02, max 6 levels, wider spacing."""
    return _decide_style(positions,price,config,realized_today,closes,'m27',0.02,6,0.30,0.15,60,100,4)
def decide_lightning(positions,price,config,state=None,realized_today=0.0,closes=None):
    """Lightning Scalper style: H1 fixed 0.01, single trade, strong signal only."""
    return _decide_style(positions,price,config,realized_today,closes,'lightning',0.01,1,0.25,0.0,9999,9999,99,min_score=2)

def decide_rr13(positions,price,config,state=None,realized_today=0.0,closes=None):
    """1:3 RR martingale: single trade, SL=1.0xATR14 (clamped 0.08%-0.35%
    of price, works BTCUSD(*)/XAUUSD(*)), TP=3x SL distance. Base 0.01,
    lot doubles after a losing close (cap 0.16, 5 steps), resets to 0.01
    after a winning close. Next lot/streak persisted in bot state; last
    closed deal (ticket+profit) supplied by worker via config."""
    cfg=config or {}; st=state or {}
    pos=sorted(positions or [],key=lambda p:p.get('time') or 0)
    profit=sum(float(p.get('profit') or 0) for p in pos)
    base=0.01; cap=0.16
    next_lot=float(st.get('rrNextLot') or base); streak=int(st.get('rrStreak') or 0)
    last_ticket=st.get('rrLastTicket')
    # Process a newly closed trade exactly once.
    ct=cfg.get('_lastClosedTicket'); cp=cfg.get('_lastClosedProfit')
    if not pos and ct is not None and str(ct)!=str(last_ticket) and cp is not None:
        last_ticket=ct
        if float(cp)>0: next_lot=base; streak=0
        elif float(cp)<0: streak+=1; next_lot=min(cap,round(max(base,next_lot*2),2))
    rr={'rrNextLot':round(next_lot,2),'rrStreak':streak,'rrLastTicket':last_ticket}
    if cfg.get('command')=='close_basket':
        return {'action':'close_basket' if pos else 'none','reason':'stop','commandAck':'close_basket','disableBot':True,'profit':profit,'level':len(pos),'botModel':'rr13',**rr}
    if not cfg.get('enabled'):
        return {'action':'none','reason':'disabled','profit':profit,'level':len(pos),'botModel':'rr13',**rr}
    _b=cfg.get('sessionBaselineRealized'); rs=(realized_today-float(_b)) if _b is not None else realized_today
    tgt=float(cfg.get('dailyTargetProfitUsd') or 0); sl=float(cfg.get('dailyLossLimitUsd') or 25)
    if tgt>0 and rs+profit>=tgt:
        return {'action':'close_basket' if pos else 'none','reason':'daily_target_reached','disableBot':True,'profit':profit,'level':len(pos),'realizedSession':round(rs,2),'botModel':'rr13',**rr}
    if rs+profit<=-abs(sl):
        return {'action':'close_basket' if pos else 'none','reason':'daily_loss_stop','disableBot':True,'profit':profit,'level':len(pos),'botModel':'rr13',**rr}
    analysis=analyze_side(closes); side=str(cfg.get('side') or 'auto').lower()
    chosen=side if side in ('buy','sell') else analysis['side']
    if pos:
        # Virtual backup if broker rejected SL/TP at open: close at -1R/+3R.
        risk=float(st.get('rrRiskUsd') or 0)
        if risk>0 and profit<=-risk:
            return {'action':'close_basket','reason':'rr_sl','profit':profit,'level':1,'target':round(3*risk,2),'analysis':analysis,'botModel':'rr13',**rr}
        if risk>0 and profit>=3*risk:
            return {'action':'close_basket','reason':'rr_tp','profit':profit,'level':1,'target':round(3*risk,2),'analysis':analysis,'botModel':'rr13',**rr}
        return {'action':'none','reason':'waiting','profit':profit,'level':1,'target':round(3*risk,2) if risk else None,'analysis':analysis,'botModel':'rr13',**rr}
    c=[float(x) for x in (closes or []) if x]
    atr=sum(abs(c[i]-c[i-1]) for i in range(len(c)-14,len(c)))/14 if len(c)>=15 else 0
    px=float(price or (c[-1] if c else 0))
    dist=max(px*0.0008,min(px*0.0035,atr)) if px else atr
    if not px or dist<=0:
        return {'action':'none','reason':'waiting_signal','profit':0,'level':0,'analysis':analysis,'botModel':'rr13',**rr}
    lot=round(min(cap,max(base,next_lot)),2)
    contract=float(cfg.get('_contractSize') or 1)
    risk_usd=round(lot*contract*dist,2)
    if chosen=='buy': sl_price, tp_price = px-dist, px+3*dist
    else: sl_price, tp_price = px+dist, px-3*dist
    return {'action':'open','side':chosen,'volume':lot,'reason':'rr13_'+chosen,'profit':0,'level':0,
            'target':round(3*risk_usd,2),'analysis':analysis,'botModel':'rr13',
            'slPrice':round(sl_price,5),'tpPrice':round(tp_price,5),'rrRiskUsd':risk_usd,
            'rrSlDist':round(dist,4),**rr}

def decide_model(model,positions,price,config,state=None,realized_today=0.0,closes=None):
    m=str(model or 'bot1').lower()
    if m=='bot2': return decide_bot2(positions,price,config,state,realized_today,closes=closes)
    if m=='axiom': return decide_axiom(positions,price,config,state,realized_today,closes=closes)
    if m=='m27': return decide_m27(positions,price,config,state,realized_today,closes=closes)
    if m=='lightning': return decide_lightning(positions,price,config,state,realized_today,closes=closes)
    if m=='rr13': return decide_rr13(positions,price,config,state,realized_today,closes=closes)
    return decide(positions,price,config,state,realized_today,closes=closes)
