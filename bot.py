import html
import json
import os
import time
import requests

TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"].strip()
CHANNEL_ID = os.environ["CHANNEL_ID"].strip()
VIP_CHANNEL_ID = os.environ.get("VIP_CHANNEL_ID", "").strip()
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"].strip()
VIP_PRICE_USDC = int(float(os.environ.get("VIP_PRICE_USDC", "20")))
IS_MANUAL_RUN = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"

STATE_FILE = "state.json"
MIN_VOLUME_24H = 20000      # Minimum $20k 24h volume
VIP_SPIKE_THRESHOLD = 0.04  # Alert when odds move >= 4% in 30 mins
COOLDOWN_SECONDS = 6 * 3600
MAX_ALERTS_PER_RUN = 3


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return {
                    "prices": data.get("prices", {}),
                    "alerted": data.get("alerted", {}),
                    "pending_public": data.get("pending_public", []),
                }
        except Exception:
            pass
    return {"prices": {}, "alerted": {}, "pending_public": []}


def save_state(state):
    now = time.time()
    state["alerted"] = {
        k: v for k, v in state["alerted"].items() if now - v < 7 * 86400
    }
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)


def get_bot_username():
    try:
        resp = requests.get(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getMe", timeout=15
        )
        if resp.ok:
            return resp.json().get("result", {}).get("username", "")
    except Exception:
        pass
    return ""


def parse_yes_price(market):
    raw = market.get("outcomePrices")
    try:
        prices = json.loads(raw) if isinstance(raw, str) else raw
        if isinstance(prices, list) and len(prices) >= 1:
            return float(prices[0])
    except Exception:
        return None
    return None


def get_market_url(market):
    events = market.get("events")
    if isinstance(events, list) and events and events[0].get("slug"):
        return f"https://polymarket.com/event/{events[0]['slug']}"
    if market.get("slug"):
        return f"https://polymarket.com/event/{market['slug']}"
    return "https://polymarket.com"


def fetch_markets():
    url = "https://gamma-api.polymarket.com/markets"
    params = {
        "active": "true",
        "closed": "false",
        "limit": 60,
        "order": "volume24hr",
        "ascending": "false",
    }
    resp = requests.get(url, params=params, timeout=20)
    resp.raise_for_status()
    return resp.json()


def analyze_with_gemini(question, yes_pct, diff_pct, window_label, vol_24h):
    direction = "SURGED" if diff_pct > 0 else "DROPPED"
    prompt = (
        f"You are a sharp Polymarket prediction market analyst. "
        f"Write a concise English breakdown (max 3 short bullet points starting with '-', total under 55 words, no markdown bold ** or #) "
        f"for this odds move:\n"
        f"- Market: {question}\n"
        f"- Current YES odds: {yes_pct:.1f}% ({direction} {abs(diff_pct):.1f}% in {window_label})\n"
        f"- 24h Volume: ${vol_24h:,.0f}\n"
        f"Cover: (1) What this flow signals, (2) Likely catalyst/news driver, (3) Key risk to watch."
    )

    payload = {"contents": [{"parts": [{"text": prompt}]}]}
    for model in ("gemini-2.5-flash", "gemini-2.0-flash"):
        try:
            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{model}:generateContent?key={GEMINI_API_KEY}"
            )
            resp = requests.post(url, json=payload, timeout=25)
            if resp.ok:
                data = resp.json()
                text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
                if text:
                    return text
        except Exception as exc:
            print(f"Error calling {model}: {exc}")

    return "- Sharp odds repricing detected on heavy liquidity.\n- Check breaking news feeds before positioning.\n- Watch order book depth for potential mean reversion."


def send_telegram(chat_id, message_html, reply_markup=None):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": message_html,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    resp = requests.post(url, json=payload, timeout=20)
    if not resp.ok:
        raise RuntimeError(f"Telegram send error ({resp.status_code}): {resp.text}")


def build_message(item, is_vip=True):
    icon = "🟢" if item["diff"] > 0 else "🔴"
    sign = "+" if item["diff"] > 0 else ""
    question = html.escape(item["question"])
    ai_note = html.escape(item["analysis"])
    url = html.escape(item["url"])

    if is_vip:
        header = f"⚡ <b>[VIP REAL-TIME] POLYMARKET ODDS ALERT ({item['window']})</b>"
        footer = f'🔗 <a href="{url}">Trade on Polymarket</a>'
    else:
        header = "⏱️ <b>[30-MIN DELAYED] POLYMARKET ODDS ALERT</b>"
        footer = (
            f'🔗 <a href="{url}">View on Polymarket</a>\n\n'
            f"<i>💡 VIP members received this alert 30 minutes earlier. "
            f"Upgrade below for instant signals (${VIP_PRICE_USDC} USDC/mo).</i>"
        )

    return (
        f"{header}\n\n"
        f"📌 <b>{question}</b>\n\n"
        f"{icon} YES Odds: <b>{item['yes_pct']:.1f}%</b> ({sign}{item['diff_pct']:.1f}%)\n"
        f"💰 24h Volume: <b>${item['vol_24h']:,.0f}</b>\n\n"
        f"🤖 <b>AI Quick Take:</b>\n{ai_note}\n\n"
        f"{footer}"
    )


def main():
    state = load_state()
    prev_prices = state["prices"]
    alerted = state["alerted"]
    pending_public = state["pending_public"]
    is_first_run = len(prev_prices) == 0
    bot_username = get_bot_username()

    vip_button = None
    if bot_username:
        vip_button = {
            "inline_keyboard": [
                [
                    {
                        "text": f"💎 Unlock Real-Time VIP (${VIP_PRICE_USDC} USDC/mo)",
                        "url": f"https://t.me/{bot_username}?start=vip",
                    }
                ]
            ]
        }

    # 1. Publish 30-min delayed alert to Public channel as social proof
    if VIP_CHANNEL_ID and pending_public:
        for old_item in pending_public[:1]:
            send_telegram(
                CHANNEL_ID, build_message(old_item, is_vip=False), reply_markup=vip_button
            )
            print(f"Published delayed alert to Public: {old_item['question']}")
        pending_public = []

    # 2. Scan active Polymarket markets
    markets = fetch_markets()
    now = time.time()
    new_prices = {}
    realtime_alerts = []
    fallback_candidates = []

    for m in markets:
        mid = str(m.get("id", ""))
        question = m.get("question")
        if not mid or not question:
            continue

        yes_price = parse_yes_price(m)
        if yes_price is None:
            continue

        new_prices[mid] = yes_price
        vol_24h = float(m.get("volume24hr") or 0)

        if vol_24h < MIN_VOLUME_24H or yes_price <= 0.02 or yes_price >= 0.98:
            continue

        in_cooldown = (now - alerted.get(mid, 0)) < COOLDOWN_SECONDS

        if mid in prev_prices and not in_cooldown:
            diff = yes_price - prev_prices[mid]
            if abs(diff) >= VIP_SPIKE_THRESHOLD:
                realtime_alerts.append({
                    "id": mid,
                    "question": question,
                    "yes_pct": yes_price * 100,
                    "diff": diff,
                    "diff_pct": diff * 100,
                    "vol_24h": vol_24h,
                    "window": "30m",
                    "url": get_market_url(m),
                })

        day_change = float(m.get("oneDayPriceChange") or 0)
        if abs(day_change) >= 0.03:
            fallback_candidates.append({
                "id": mid,
                "question": question,
                "yes_pct": yes_price * 100,
                "diff": day_change,
                "diff_pct": day_change * 100,
                "vol_24h": vol_24h,
                "window": "24h",
                "url": get_market_url(m),
            })

    realtime_alerts.sort(key=lambda x: abs(x["diff"]), reverse=True)
    selected = realtime_alerts[:MAX_ALERTS_PER_RUN]

    if not selected and (is_first_run or IS_MANUAL_RUN) and fallback_candidates:
        fallback_candidates.sort(key=lambda x: abs(x["diff"]), reverse=True)
        selected = fallback_candidates[:1]

    next_pending_public = []
    for idx, item in enumerate(selected):
        item["analysis"] = analyze_with_gemini(
            item["question"],
            item["yes_pct"],
            item["diff_pct"],
            item["window"],
            item["vol_24h"],
        )
        if VIP_CHANNEL_ID:
            send_telegram(VIP_CHANNEL_ID, build_message(item, is_vip=True))
            print(f"Sent real-time VIP alert: {item['question']}")
            if idx == 0:
                next_pending_public.append(item)
        else:
            send_telegram(
                CHANNEL_ID, build_message(item, is_vip=False), reply_markup=vip_button
            )
        alerted[item["id"]] = now

    state["prices"] = new_prices
    state["alerted"] = alerted
    state["pending_public"] = next_pending_public
    save_state(state)


if __name__ == "__main__":
    main()
