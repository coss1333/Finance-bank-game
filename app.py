
import streamlit as st
import pandas as pd
import numpy as np
import yfinance as yf
from datetime import date, timedelta

st.set_page_config(page_title="Банковская игра", page_icon="💵", layout="wide")

# -------------------------
# Помощники
# -------------------------
@st.cache_data(ttl=60*60)
def load_history(tickers, start):
    data = {}
    for t in tickers:
        try:
            df = yf.download(t, start=start, progress=False, auto_adjust=True, threads=True)
            if not df.empty:
                df = df[['Close']].dropna().rename(columns={'Close': 'close'})
                data[t] = df
        except Exception as e:
            st.warning(f"Не удалось загрузить {t}: {e}")
    return data

def todays_price(series, dt):
    # Возвращает ближайшую доступную цену к дате dt (если выходной)
    if series is None or series.empty:
        return None
    if dt in series.index:
        return float(series.loc[dt, 'close'])
    # найти последний доступный день до dt
    prev = series.loc[:dt]
    if prev.empty:
        return None
    return float(prev.iloc[-1]['close'])

# Собираем объединённый список торговых дат
def union_trading_dates(hist, instruments):
    date_sets = []
    for name, info in instruments.items():
        t = info["ticker"]
        if t in hist and not hist[t].empty and info["type"] != "cash_rate":
            date_sets.append(hist[t].index)
    if date_sets:
        all_dates = sorted(set().union(*[set(idx.date) for idx in date_sets]))
    else:
        all_dates = []
    return all_dates

# -------------------------
# Инструменты (тикеры Yahoo Finance)
# -------------------------
INSTRUMENTS = {
    # Акции (ETF широкого рынка для простоты)
    "SPY (S&P 500 ETF)": {"ticker": "SPY", "type": "equity"},
    "QQQ (Nasdaq 100 ETF)": {"ticker": "QQQ", "type": "equity"},
    "DIA (Dow 30 ETF)": {"ticker": "DIA", "type": "equity"},

    # Сырьё
    "Золото (фьючерс GC=F)": {"ticker": "GC=F", "type": "commodity"},
    "Нефть WTI (CL=F)": {"ticker": "CL=F", "type": "commodity"},
    "Серебро (SI=F)": {"ticker": "SI=F", "type": "commodity"},

    # Валюты (котировка в USD)
    "EURUSD (EUR=X)": {"ticker": "EURUSD=X", "type": "fx"},
    "GBPUSD (GBP=X)": {"ticker": "GBPUSD=X", "type": "fx"},
    "USDJPY (JPY=X)": {"ticker": "JPY=X", "type": "fx"},

    # Долговые рынки (через ETF)
    "IEF (7–10Y UST ETF)": {"ticker": "IEF", "type": "bond_etf"},
    "TLT (20+Y UST ETF)": {"ticker": "TLT", "type": "bond_etf"},

    # Кэш-ставка: 13-нед. T-bill доходность (годовая, %), прокси для доходности на кэш
    "Кэш-ставка (^IRX)": {"ticker": "^IRX", "type": "cash_rate"},
}

DEFAULT_START = (date.today() - timedelta(days=365*5))
ALL_TICKERS = [v["ticker"] for v in INSTRUMENTS.values()]

# -------------------------
# Состояние игры
# -------------------------
if "game" not in st.session_state:
    st.session_state.game = {
        "started": False,
        "start_date": DEFAULT_START,
        "current_date": DEFAULT_START,
        "initial_cash": 100_000.0,
        "cash": 100_000.0,
        "positions": {},            # {ticker: {"units": float, "avg_price": float}}
        "history": [],              # список записей дневного баланса
        "fees_bp": 10,              # комиссии (б.п.) = 0.10%
        "slippage_bp": 5,           # проскальзывание (б.п.) = 0.05%
    }

game = st.session_state.game

# -------------------------
# Боковая панель
# -------------------------
st.sidebar.title("⚙️ Настройки игры")
initial_cash = st.sidebar.number_input("Начальный капитал (USD)", min_value=1000, value=int(game["initial_cash"]), step=1000)
start_date = st.sidebar.date_input("Дата начала симуляции", value=game["start_date"], min_value=date(2005,1,1), max_value=date.today())
fees_bp = st.sidebar.slider("Комиссия брокера (б.п.)", 0, 50, game["fees_bp"])
slip_bp = st.sidebar.slider("Проскальзывание (б.п.)", 0, 50, game["slippage_bp"])
reset_btn = st.sidebar.button("🆕 Новая игра")

if reset_btn or not game["started"] or initial_cash != game["initial_cash"] or start_date != game["start_date"] or fees_bp != game["fees_bp"] or slip_bp != game["slippage_bp"]:
    # Сброс / запуск новой игры
    st.session_state.game = {
        "started": True,
        "start_date": start_date,
        "current_date": start_date,
        "initial_cash": float(initial_cash),
        "cash": float(initial_cash),
        "positions": {},
        "history": [],
        "fees_bp": fees_bp,
        "slippage_bp": slip_bp,
    }
    game = st.session_state.game
    st.sidebar.success("Игра инициализирована.")

# -------------------------
# Загрузка данных
# -------------------------
st.info("Загружаем исторические данные (первый запуск может занять до 10 секунд)...")
hist = load_history(ALL_TICKERS, start=game["start_date"] - timedelta(days=5))

# Все торговые даты
all_trading_dates = union_trading_dates(hist, INSTRUMENTS)
if not all_trading_dates:
    all_trading_dates = [game["start_date"]]

# Уточняем текущую дату по ближайшему торговому дню
after = [d for d in all_trading_dates if d >= game["start_date"]]
if after:
    game["current_date"] = max(game["current_date"], after[0])

# -------------------------
# Функции оценки портфеля
# -------------------------
def portfolio_value(dt):
    total = game["cash"]
    for ticker, pos in game["positions"].items():
        series = hist.get(ticker)
        px = todays_price(series, pd.Timestamp(dt))
        if px is not None:
            total += pos["units"] * px
    return total

def apply_cash_yield(prev_dt, dt):
    # Начисляем проценты на кэш по прокси ^IRX (годовых, %)
    t = INSTRUMENTS["Кэш-ставка (^IRX)"]["ticker"]
    series = hist.get(t)
    if series is None or series.empty: 
        return
    y_prev = todays_price(series, pd.Timestamp(prev_dt))
    y_cur = todays_price(series, pd.Timestamp(dt))
    y = y_cur if y_cur is not None else y_prev
    if y is None:
        return
    # Простейшая дневная капитализация по актуальной ставке
    annual_rate = max(y, 0.0) / 100.0
    days = (pd.Timestamp(dt) - pd.Timestamp(prev_dt)).days
    if days <= 0:
        return
    daily_rate = annual_rate / 360.0  # денежный рынок обычно 360
    game["cash"] *= (1.0 + daily_rate * days)

def step_day():
    # Сохранить историю до шага
    cur_val = portfolio_value(game["current_date"])
    game["history"].append({"date": game["current_date"], "value": cur_val, "cash": game["cash"]})

    # Перейти к следующему торговому дню
    if not all_trading_dates:
        return
    pos = all_trading_dates.index(game["current_date"])
    if pos < len(all_trading_dates) - 1:
        prev = game["current_date"]
        game["current_date"] = all_trading_dates[pos + 1]
        # Начислить проценты на кэш
        apply_cash_yield(prev, game["current_date"])

def trade(ticker, side, amount_usd):
    # Покупаем/продаём на сумму USD по рыночной цене текущего дня + комиссии/проскальзывание
    dt = game["current_date"]
    px = todays_price(hist.get(ticker), pd.Timestamp(dt))
    if px is None:
        st.error("Нет цены для торговли сегодня.")
        return
    # Применяем проскальзывание и комиссию
    slip = game["slippage_bp"] / 10000.0
    fee = game["fees_bp"] / 10000.0
    if side == "buy":
        trade_px = px * (1 + slip)
        units = amount_usd / trade_px if trade_px > 0 else 0
        cost = units * trade_px
        commission = cost * fee
        total_cost = cost + commission
        if total_cost > game["cash"] + 1e-9:
            st.error("Недостаточно кэша.")
            return
        game["cash"] -= total_cost
        pos = game["positions"].get(ticker, {"units": 0.0, "avg_price": 0.0})
        new_units = pos["units"] + units
        if new_units > 0:
            pos["avg_price"] = (pos["avg_price"] * pos["units"] + trade_px * units) / new_units
        pos["units"] = new_units
        game["positions"][ticker] = pos
        st.success(f"Куплено {units:.4f} ед. {ticker} по цене {trade_px:.4f} USD; комиссия {commission:.2f} USD.")
    else:
        # sell
        pos = game["positions"].get(ticker, {"units": 0.0, "avg_price": 0.0})
        if pos["units"] <= 0:
            st.error("Нет позиции для продажи.")
            return
        trade_px = px * (1 - slip)
        units = min(pos["units"], amount_usd / trade_px if trade_px > 0 else 0)
        revenue = units * trade_px
        commission = revenue * fee
        net = revenue - commission
        pos["units"] -= units
        if pos["units"] <= 1e-9:
            del game["positions"][ticker]
        else:
            game["positions"][ticker] = pos
        game["cash"] += net
        st.success(f"Продано {units:.4f} ед. {ticker} по цене {trade_px:.4f} USD; комиссия {commission:.2f} USD.")

# -------------------------
# Верхняя панель
# -------------------------
st.title("💵 Элементарная банковская игра (реальные рынки)")
st.caption("Торговля упрощена, все суммы в виртуальных USD. Данные и котировки загружаются с Yahoo Finance (yfinance).")

col1, col2, col3, col4 = st.columns(4)
with col1:
    st.metric("Текущая дата", str(game["current_date"]))
with col2:
    st.metric("Кэш (USD)", f"{game['cash']:.2f}")
with col3:
    st.metric("Стоимость портфеля", f"{portfolio_value(game['current_date']):.2f}")
with col4:
    rr = (portfolio_value(game["current_date"]) / game["initial_cash"] - 1.0) * 100.0
    st.metric("Доходность с начала игры", f"{rr:.2f}%")

# -------------------------
# Управление
# -------------------------
st.subheader("🛒 Сделка")
left, right = st.columns([1,1.2])

with left:
    instrument_name = st.selectbox("Инструмент", list(INSTRUMENTS.keys()))
    tck = INSTRUMENTS[instrument_name]["ticker"]
    px = todays_price(hist.get(tck), pd.Timestamp(game["current_date"]))
    if px is not None and INSTRUMENTS[instrument_name]["type"] != "cash_rate":
        st.write(f"Текущая цена: **{px:.6f} USD** за единицу.")
    elif INSTRUMENTS[instrument_name]["type"] == "cash_rate":
        st.write("Это не торгуемый инструмент. Ставка влияет на доходность кэша.")
    side = st.radio("Действие", ["Купить", "Продать"], horizontal=True)
    amount = st.number_input("Сумма сделки (USD)", min_value=0.0, value=1000.0, step=100.0)
    trade_btn = st.button("Выполнить сделку")

    if trade_btn:
        if INSTRUMENTS[instrument_name]["type"] == "cash_rate":
            st.error("Нельзя торговать ставкой непосредственно. Она влияет на кэш.")
        else:
            trade(tck, "buy" if side == "Купить" else "sell", amount)

with right:
    st.write("### ⏭️ Ход симуляции")
    st.write("Нажимайте «Следующий день», чтобы перемещаться по историческим рыночным данным.")
    st.button("Следующий день", on_click=step_day)
    st.write("")
    st.write("### 📜 Позиции")
    pos_rows = []
    for name, info in INSTRUMENTS.items():
        t = info["ticker"]
        pos = game["positions"].get(t)
        if pos:
            cur_px = todays_price(hist.get(t), pd.Timestamp(game["current_date"])) or 0.0
            mkt = pos["units"] * cur_px
            pnl = (cur_px - pos["avg_price"]) * pos["units"]
            pos_rows.append({
                "Инструмент": name,
                "Тикер": t,
                "Единиц": round(pos["units"], 6),
                "Средняя цена": round(pos["avg_price"], 6),
                "Текущая цена": round(cur_px, 6),
                "Рыночная стоимость": round(mkt, 2),
                "Нереализ. P&L": round(pnl, 2),
            })
    if pos_rows:
        st.dataframe(pd.DataFrame(pos_rows), use_container_width=True)
    else:
        st.info("Позиции отсутствуют.")

# -------------------------
# Графики и история
# -------------------------
st.subheader("📈 История стоимости портфеля")
if game["history"]:
    hist_df = pd.DataFrame(game["history"]).drop_duplicates("date").set_index("date").sort_index()
    st.line_chart(hist_df["value"])
else:
    st.info("История появится после хода симуляции.")

st.subheader("📊 График цены выбранного инструмента")
if INSTRUMENTS[instrument_name]["type"] != "cash_rate" and tck in hist and not hist[tck].empty:
    df = hist[tck].copy()
    df = df[df.index.date >= game["start_date"]]
    st.line_chart(df["close"])
else:
    st.info("Для ставки по кэшу график цены не отображается.")

st.divider()
with st.expander("ℹ️ Об игре и упрощениях"):
    st.markdown("""
- Игра использует **исторические данные** Yahoo Finance. Нажимая "Следующий день", вы идёте по реальным датам торгов.
- Кэш приносит доходность по прокси **13-недельных векселей США** (^IRX), начисление — линейное по 360-дневной базе.
- Торговля происходит по цене закрытия текущего дня с **проскальзыванием** и **комиссией** (настраиваются).
- Поддерживаются акции/ETF, валюты, сырьё и облигации (через ETF). Всё в USD.
- Это **обучающая игра**, а не инвестиционный совет.
""")
