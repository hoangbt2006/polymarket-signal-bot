import html
import json
import os
import time
import requests

TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"].strip()
CHANNEL_ID = os.environ["CHANNEL_ID"].strip()
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"].strip()
IS_MANUAL_RUN = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"

STATE_FILE = "state.json"
MIN_VOLUME_24H = 20000      # Chi quet keo co thanh khoan 24h tu 20,000 USDC tro len
SPIKE_THRESHOLD = 0.05      # Canh bao khi ty le keo bien dong >= 5% trong 30 phut
COOLDOWN_SECONDS = 6 * 3600 # Khong bao lai cung 1 keo trong vong 6 tieng
MAX_ALERTS_PER_RUN = 3


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return {
                    "prices": data.get("prices", {}),
                    "alerted": data.get("alerted", {}),
                }
        except Exception:
            pass
    return {"prices": {}, "alerted": {}}


def save_state(state):
    now = time.time()
    # Don dep lich su canh bao cu hon 7 ngay
    state["alerted"] = {
        k: v for k, v in state["alerted"].items() if now - v < 7 * 86400
    }
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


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
    direction = "TĂNG" if diff_pct > 0 else "GIẢM"
    prompt = (
        f"Bạn là chuyên gia phân tích thị trường dự đoán Polymarket. "
        f"Hãy viết phân tích cực ngắn gọn (tối đa 3 gạch đầu dòng, tổng dưới 65 từ, bằng tiếng Việt, không dùng ký tự markdown ** hay #) "
        f"cho biến động sau:\n"
        f"- Kèo: {question}\n"
        f"- Xác suất YES hiện tại: {yes_pct:.1f}% ({direction} {abs(diff_pct):.1f}% trong {window_label})\n"
        f"- Khối lượng 24h: ${vol_24h:,.0f}\n"
        f"Nội dung 3 dòng gồm: (1) Ý nghĩa biến động dòng tiền, (2) Yếu tố/tin tức có thể tác động, (3) Điểm cần chú ý."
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
            print(f"Loi goi {model}: {exc}")

    return "Dòng tiền đang biến động nhanh trên kèo này. Hãy kiểm tra thêm tin tức chính thống trước khi ra quyết định."


def send_telegram(message_html):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHANNEL_ID,
        "text": message_html,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    resp = requests.post(url, json=payload, timeout=20)
    if not resp.ok:
        raise RuntimeError(f"Loi gui Telegram ({resp.status_code}): {resp.text}")


def build_message(item):
    icon = "🟢" if item["diff"] > 0 else "🔴"
    sign = "+" if item["diff"] > 0 else ""
    question = html.escape(item["question"])
    ai_note = html.escape(item["analysis"])
    url = html.escape(item["url"])

    return (
        f"🚨 <b>BIẾN ĐỘNG POLYMARKET ({item['window']})</b>\n\n"
        f"📌 <b>{question}</b>\n\n"
        f"{icon} Tỷ lệ YES: <b>{item['yes_pct']:.1f}%</b> ({sign}{item['diff_pct']:.1f}%)\n"
        f"💰 Volume 24h: <b>${item['vol_24h']:,.0f}</b>\n\n"
        f"🤖 <b>Góc nhìn AI:</b>\n{ai_note}\n\n"
        f"🔗 <a href=\"{url}\">Xem trực tiếp trên Polymarket</a>"
    )


def main():
    state = load_state()
    prev_prices = state["prices"]
    alerted = state["alerted"]
    is_first_run = len(prev_prices) == 0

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

        # Bo qua keo thanh khoan thap hoac gan nhu da nga ngu (<2% hoac >98%)
        if vol_24h < MIN_VOLUME_24H or yes_price <= 0.02 or yes_price >= 0.98:
            continue

        in_cooldown = (now - alerted.get(mid, 0)) < COOLDOWN_SECONDS

        # 1. Kiem tra bien dong thuc te so voi 30 phut truoc
        if mid in prev_prices and not in_cooldown:
            diff = yes_price - prev_prices[mid]
            if abs(diff) >= SPIKE_THRESHOLD:
                realtime_alerts.append({
                    "id": mid,
                    "question": question,
                    "yes_pct": yes_price * 100,
                    "diff": diff,
                    "diff_pct": diff * 100,
                    "vol_24h": vol_24h,
                    "window": "30 phút qua",
                    "url": get_market_url(m),
                })

        # 2. Luu ung vien bien dong 24h de dung cho lan chay thu dau tien
        day_change = float(m.get("oneDayPriceChange") or 0)
        if abs(day_change) >= 0.03:
            fallback_candidates.append({
                "id": mid,
                "question": question,
                "yes_pct": yes_price * 100,
                "diff": day_change,
                "diff_pct": day_change * 100,
                "vol_24h": vol_24h,
                "window": "24 giờ qua",
                "url": get_market_url(m),
            })

    # Sap xep theo do bien dong manh nhat
    realtime_alerts.sort(key=lambda x: abs(x["diff"]), reverse=True)
    selected = realtime_alerts[:MAX_ALERTS_PER_RUN]

    # Lan chay dau tien hoac bam chay thu cong -> gui ngay 1 keo manh nhat 24h de kiem tra
    if not selected and (is_first_run or IS_MANUAL_RUN) and fallback_candidates:
        fallback_candidates.sort(key=lambda x: abs(x["diff"]), reverse=True)
        selected = fallback_candidates[:1]

    if not selected:
        print("Khong co keo nao bien dong manh dot bien trong 30 phut qua.")
    else:
        for item in selected:
            item["analysis"] = analyze_with_gemini(
                item["question"],
                item["yes_pct"],
                item["diff_pct"],
                item["window"],
                item["vol_24h"],
            )
            msg = build_message(item)
            send_telegram(msg)
            alerted[item["id"]] = now
            print(f"Da gui canh bao thanh cong: {item['question']}")

    state["prices"] = new_prices
    state["alerted"] = alerted
    save_state(state)


if __name__ == "__main__":
    main()
