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
 'cross106':{'magic':770007,'label':'106 v2 Hedged Cross'},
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
    # Only a missing/empty model defaults to BOT 1. An explicitly set but
    # unknown model must never silently fall back to BOT 1 (wrong magic /
    # wrong strategy): block with no action. Closing an unknown model's
    # basket is the worker's job (it knows cfg.magic), not BOT 1's.
    m=str(model).strip().lower() if model is not None and str(model).strip() else 'bot1'
    if m=='bot1': return decide(positions,price,config,state,realized_today,closes=closes)
    if m=='bot2': return decide_bot2(positions,price,config,state,realized_today,closes=closes)
    if m=='axiom': return decide_axiom(positions,price,config,state,realized_today,closes=closes)
    if m=='m27': return decide_m27(positions,price,config,state,realized_today,closes=closes)
    if m=='lightning': return decide_lightning(positions,price,config,state,realized_today,closes=closes)
    if m=='rr13': return decide_rr13(positions,price,config,state,realized_today,closes=closes)
    if m=='cross106': return decide_cross106(positions,price,config,state,realized_today,closes=closes)
    pos=list(positions or [])
    return {'action':'none','reason':'unknown_bot_model','blocked':True,'botModel':m,
            'profit':round(sum(float(p.get('profit') or 0) for p in pos),2),'level':len(pos)}

# --- 106 v2 Hedged Cross Bracket (merged Exness + JustMarkets editions) ---
# Faithful port of 106_v2.mq5 / 106_v2_JustMarkets.mq5 (same strategy;
# JustMarkets edition adds digit-agnostic pip scaling + smart filling,
# both handled here / in mt5_pool._send). Defaults: base 0.01/leg,
# SL 200 pips, BE trigger 35 lock 8, trail start 50 gap 35 (x1.35 in
# deficit), re-entry 15s, recovery x2 cap 0.40, pyramid 1x, full-recovery
# close at deficit+$0.50, margin cap 35% free. Designed for XAUUSD
# (200 pips = $2.00 gold); pip distances kept faithful on BTCUSD too.
def _cross_norm(lot,cfg):
    vmin=float(cfg.get('_volumeMin') or 0.01); vmax=float(cfg.get('_volumeMax') or 100)
    vstep=float(cfg.get('_volumeStep') or 0.01) or 0.01
    v=round(round(float(lot)/vstep)*vstep,8)
    return round(max(vmin,min(vmax,v)),2) if vstep>=0.01 else max(vmin,min(vmax,v))

def decide_cross106(positions,price,config,state=None,realized_today=0.0,closes=None):
    cfg=config or {}; st=state or {}
    pos=sorted(positions or [],key=lambda p:p.get('time') or 0)
    profit=sum(float(p.get('profit') or 0) for p in pos)
    base=_cross_norm(0.01,cfg); cap=0.40
    # Fresh Start (new runId) resets deficits/lots like EA OnInit.
    run_id=cfg.get('runId')
    fresh = bool(run_id) and st.get('crossRunId')!=run_id
    if fresh:
        buy_lot=sell_lot=base; buy_def=sell_def=0.0; pyramid=False; last_entry=0; processed=[]
    else:
        buy_lot=float(st.get('crossBuyLot') or base); sell_lot=float(st.get('crossSellLot') or base)
        buy_def=float(st.get('crossBuyDeficit') or 0); sell_def=float(st.get('crossSellDeficit') or 0)
        pyramid=bool(st.get('crossPyramidDone')); last_entry=float(st.get('crossLastEntryAt') or 0)
        processed=[str(x) for x in (st.get('crossProcessedDeals') or [])]
    # Per-side deficit accounting from newly closed deals (EA OnTradeTransaction).
    # Deal side is opposite the closed position: closing BUY => sell deal.
    for d in (cfg.get('_closedDeals') or []):
        did=str(d.get('id'))
        if did in processed: continue
        processed.append(did)
        p=float(d.get('profit') or 0); was_buy=str(d.get('side')).lower()=='sell'
        if was_buy:
            if p<0: buy_def+=abs(p); buy_lot=_cross_norm(min(cap,buy_lot*2.0),cfg)
            elif p>0:
                buy_def=max(0.0,buy_def-p)
                if buy_def<=0.005: buy_def=0.0; buy_lot=base
        else:
            if p<0: sell_def+=abs(p); sell_lot=_cross_norm(min(cap,sell_lot*2.0),cfg)
            elif p>0:
                sell_def=max(0.0,sell_def-p)
                if sell_def<=0.005: sell_def=0.0; sell_lot=base
    processed=processed[-200:]
    def out(**kw):
        d={'botModel':'cross106','profit':round(profit,2),'level':len(pos),
           'crossRunId':run_id,'crossBuyLot':buy_lot,'crossSellLot':sell_lot,
           'crossBuyDeficit':round(buy_def,2),'crossSellDeficit':round(sell_def,2),
           'crossPyramidDone':pyramid,'crossLastEntryAt':last_entry,
           'crossProcessedDeals':processed,
           'target':round(max(buy_def,sell_def)+0.50,2) if max(buy_def,sell_def)>0 else None}
        d.update(kw); return d
    if cfg.get('command')=='close_basket':
        return out(action='close_basket' if pos else 'none',reason='stop',commandAck='close_basket',disableBot=True)
    if not cfg.get('enabled'):
        return out(action='none',reason='disabled')
    _b=cfg.get('sessionBaselineRealized'); rs=(realized_today-float(_b)) if _b is not None else realized_today
    tgt=float(cfg.get('dailyTargetProfitUsd') or 0); sess_sl=float(cfg.get('dailyLossLimitUsd') or 25)
    if tgt>0 and rs+profit>=tgt:
        return out(action='close_basket' if pos else 'none',reason='daily_target_reached',disableBot=True,realizedSession=round(rs,2))
    if rs+profit<=-abs(sess_sl):
        return out(action='close_basket' if pos else 'none',reason='daily_loss_stop',disableBot=True,realizedSession=round(rs,2))
    bid=float(cfg.get('_bid') or price or 0); ask=float(cfg.get('_ask') or price or 0)
    point=float(cfg.get('_point') or 0.01); digits=int(cfg.get('_digits') or 2)
    pip=point*10.0 if digits in (3,5) else point
    min_dist=(max(int(cfg.get('_stopsLevel') or 0),int(cfg.get('_freezeLevel') or 0),10)+5)*point
    now=float(cfg.get('_now') or 0)
    if not pos:
        pyramid=False
        if buy_def<=0: buy_lot=base
        if sell_def<=0: sell_lot=base
        if last_entry and now and (now-last_entry)<15:
            return out(action='none',reason='cross_reentry_wait')
        bl=_cross_norm(buy_lot,cfg); sl_=_cross_norm(sell_lot,cfg)
        # Margin cap: shrink larger recovery leg step by step (EA OpenCross).
        free=float(cfg.get('_freeMargin') or 0)
        mb=float(cfg.get('_marginPerLotBuy') or 0); ms=float(cfg.get('_marginPerLotSell') or 0)
        vstep=float(cfg.get('_volumeStep') or 0.01) or 0.01
        if free>0 and (mb>0 or ms>0):
            while (bl>base or sl_>base) and (bl*mb+sl_*ms)>(free*0.35):
                if bl>=sl_ and bl>base: bl=_cross_norm(bl-vstep,cfg)
                elif sl_>base: sl_=_cross_norm(sl_-vstep,cfg)
                else: break
            if (bl*mb+sl_*ms)>(free*0.35):
                return out(action='none',reason='cross_margin_cap')
        if not bid or not ask:
            return out(action='none',reason='waiting')
        dist=max(200.0*pip,min_dist)
        last_entry=now or last_entry
        return out(action='open',reason='cross_entry',side='buy+sell',volume=bl,
                   crossLastEntryAt=last_entry,crossPyramidDone=False,
                   openOrders=[{'side':'buy','volume':bl,'slPrice':round(ask-dist,digits)},
                               {'side':'sell','volume':sl_,'slPrice':round(bid+dist,digits)}])
    if len(pos)==1:
        p=pos[0]; is_buy=str(p.get('type') or 'buy').lower() in ('buy','0')
        side_def=buy_def if is_buy else sell_def
        if side_def>0 and profit>=side_def+0.50:
            return out(action='close_basket',reason='cross_full_recovery')
        # Survivor breakeven lock + trailing + recovery pyramid.
        be_trig=max(35.0*pip,min_dist); be_lock=8.0*pip; trail_act=max(50.0*pip,be_trig)
        open_px=float(p.get('priceOpen') or 0); cur_sl=float(p.get('stopLoss') or 0)
        vol=float(p.get('volume') or base)
        modify=[]; orders=[]
        if is_buy:
            gap=max(35.0*pip,min_dist)
            if buy_def>0: gap=max(gap,35.0*1.35*pip)
            pd=bid-open_px; desired=0.0
            if pd>=trail_act: desired=round(bid-gap,digits)
            elif pd>=be_trig: desired=round(open_px+be_lock,digits)
            if desired>open_px and desired<bid-min_dist and (cur_sl<=0 or desired>cur_sl+point*2):
                modify.append({'ticket':p.get('ticket'),'slPrice':desired})
            if (not pyramid) and buy_def>0 and cur_sl>open_px and pd>=trail_act:
                add=_cross_norm(min(cap,vol*1.0),cfg)
                orders.append({'side':'buy','volume':add,
                               'slPrice':round(ask-max(70.0*pip,min_dist),digits)})
                pyramid=True
        else:
            gap=max(35.0*pip,min_dist)
            if sell_def>0: gap=max(gap,35.0*1.35*pip)
            pd=open_px-ask; desired=0.0
            if pd>=trail_act: desired=round(ask+gap,digits)
            elif pd>=be_trig: desired=round(open_px-be_lock,digits)
            if 0<desired<open_px and desired>ask+min_dist and (cur_sl<=0 or desired<cur_sl-point*2):
                modify.append({'ticket':p.get('ticket'),'slPrice':desired})
            if (not pyramid) and sell_def>0 and 0<cur_sl<open_px and pd>=trail_act:
                add=_cross_norm(min(cap,vol*1.0),cfg)
                orders.append({'side':'sell','volume':add,
                               'slPrice':round(bid+max(70.0*pip,min_dist),digits)})
                pyramid=True
        if orders:
            return out(action='open',reason='cross_pyramid_'+orders[0]['side'],
                       side=orders[0]['side'],volume=orders[0]['volume'],
                       openOrders=orders,modifyOrders=modify)
        return out(action='none',reason='cross_survivor',modifyOrders=modify)
    return out(action='none',reason='cross_bracket_open')
