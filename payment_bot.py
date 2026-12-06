import hashlib
import json
import os
import re
import time
import requests

TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"].strip()
VIP_CHANNEL_ID = os.environ["VIP_CHANNEL_ID"].strip()
WALLET_ADDRESS_DISPLAY = os.environ["WALLET_ADDRESS"].strip()
WALLET_ADDRESS = WALLET_ADDRESS_DISPLAY.lower()
VIP_PRICE_USDC = float(os.environ.get("VIP_PRICE_USDC", "20"))

PAYMENTS_FILE = "payments.json"
SUBSCRIPTION_DAYS = 30

# Supports both Native USDC and Bridged USDC.e on Polygon
USDC_CONTRACTS = {
    "0x3c499c542cef5e3811e1192ce70d8cc03d5c3359",
    "0x2791bca1f2de4661ed88a30c99a7a9449aa84174",
}
TRANSFER_TOPIC = (
    "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
)
POLYGON_RPCS = [
    "https://polygon-bor-rpc.publicnode.com",
    "https://1rpc.io/matic",
    "https://polygon.drpc.org",
]
TX_HASH_RE = re.compile(r"0x[a-fA-F0-9]{64}")


def load_payments():
    if os.path.exists(PAYMENTS_FILE):
        try:
            with open(PAYMENTS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return {
                    "last_update_id": data.get("last_update_id", 0),
                    "used_tx_hashes": data.get("used_tx_hashes", []),
                    "subscribers": data.get("subscribers", {}),
                }
        except Exception:
            pass
    return {"last_update_id": 0, "used_tx_hashes": [], "subscribers": {}}


def save_payments(data):
    with open(PAYMENTS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def tg_call(method, payload=None):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{method}"
    resp = requests.post(url, json=payload or {}, timeout=20)
    return resp.json()


def send_msg(chat_id, text_html):
    tg_call(
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": text_html,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
    )


def get_tx_receipt(tx_hash):
    payload = {
        "jsonrpc": "2.0",
        "method": "eth_getTransactionReceipt",
        "params": [tx_hash],
        "id": 1,
    }
    for rpc in POLYGON_RPCS:
        try:
            resp = requests.post(rpc, json=payload, timeout=15)
            if resp.ok:
                data = resp.json()
                if "result" in data:
                    return data["result"]
        except Exception as exc:
            print(f"RPC error ({rpc}): {exc}")
    return "RPC_ERROR"


def verify_polygon_usdc(tx_hash):
    receipt = get_tx_receipt(tx_hash)
    if receipt == "RPC_ERROR":
        return False, "⚠️ Polygon RPC is temporarily busy. Please resend your Tx Hash in a few minutes."
    if receipt is None:
        return False, "⏳ Transaction not confirmed on Polygon yet. Please wait 1–2 minutes and paste the hash again."
    if receipt.get("status") != "0x1":
        return False, "❌ This transaction failed on-chain."

    total_usdc = 0.0
    for log in receipt.get("logs", []):
        contract = (log.get("address") or "").lower()
        topics = log.get("topics") or []
        if contract not in USDC_CONTRACTS or len(topics) < 3:
            continue
        if topics[0].lower() != TRANSFER_TOPIC:
            continue
        recipient = "0x" + topics[2][-40:].lower()
        if recipient == WALLET_ADDRESS:
            raw_amount = int(log.get("data", "0x0"), 16)
            total_usdc += raw_amount / 1_000_000

    if total_usdc < VIP_PRICE_USDC:
        return (
            False,
            f"❌ Detected <b>{total_usdc:.2f} USDC</b> sent to the VIP wallet "
            f"(minimum required: <b>{VIP_PRICE_USDC:.0f} USDC</b> on Polygon). "
            f"Please double-check the network (Polygon) and recipient address.",
        )

    return True, f"Confirmed {total_usdc:.2f} USDC on Polygon."


def create_vip_invite_link(user_id):
    res = tg_call(
        "createChatInviteLink",
        {
            "chat_id": VIP_CHANNEL_ID,
            "name": f"VIP-{user_id}",
            "member_limit": 1,
        },
    )
    if res.get("ok"):
        return res["result"]["invite_link"]
    print(f"Error creating invite link: {res}")
    return None


def cleanup_expired_subscribers(data):
    now = time.time()
    subs = data["subscribers"]
    for uid, exp_ts in list(subs.items()):
        if now > exp_ts:
            tg_call("banChatMember", {"chat_id": VIP_CHANNEL_ID, "user_id": int(uid)})
            tg_call(
                "unbanChatMember",
                {
                    "chat_id": VIP_CHANNEL_ID,
                    "user_id": int(uid),
                    "only_if_banned": True,
                },
            )
            send_msg(
                int(uid),
                "⏰ Your <b>30-day VIP access</b> has expired. "
                "Type /vip anytime to renew and regain instant Polymarket alerts.",
            )
            del subs[uid]
            print(f"Removed expired member: {uid}")


def build_payment_guide():
    return (
        f"💎 <b>UNLOCK REAL-TIME POLYMARKET VIP ALERTS</b>\n\n"
        f"✅ Instant alerts on 4%+ odds spikes (<b>30 mins ahead</b> of the public channel)\n"
        f"✅ AI-powered context & direct Polymarket links\n"
        f"✅ Duration: <b>{SUBSCRIPTION_DAYS} days</b> — 100% automated on-chain activation\n\n"
        f"💳 <b>HOW TO SUBSCRIBE ({VIP_PRICE_USDC:.0f} USDC):</b>\n"
        f"1️⃣ Send <b>{VIP_PRICE_USDC:.0f} USDC</b> (Native USDC or USDC.e both accepted)\n"
        f"2️⃣ Network: <b>Polygon (POL)</b>\n"
        f"3️⃣ Wallet Address (tap to copy):\n"
        f"<code>{WALLET_ADDRESS_DISPLAY}</code>\n\n"
        f"4️⃣ Paste your <b>Polygon Transaction Hash (0x...)</b> directly in this chat. "
        f"Our bot verifies on-chain and sends your private VIP invite link automatically within 10 minutes."
    )


def main():
    data = load_payments()
    offset = data["last_update_id"] + 1

    res = tg_call("getUpdates", {"offset": offset, "timeout": 5})
    updates = res.get("result", []) if res.get("ok") else []

    for upd in updates:
        data["last_update_id"] = max(data["last_update_id"], upd["update_id"])
        msg = upd.get("message")
        if not msg:
            continue
        chat = msg.get("chat", {})
        if chat.get("type") != "private":
            continue

        chat_id = chat["id"]
        user_id = str(msg["from"]["id"])
        text = (msg.get("text") or "").strip()

        if text.startswith("/start") or text.startswith("/vip") or text.startswith("/buy"):
            send_msg(chat_id, build_payment_guide())
            continue

        if text.startswith("/status"):
            exp_ts = data["subscribers"].get(user_id)
            if exp_ts and exp_ts > time.time():
                days_left = int((exp_ts - time.time()) // 86400) + 1
                send_msg(chat_id, f"✅ Your VIP subscription is active (~<b>{days_left} days</b> remaining).")
            else:
                send_msg(chat_id, "You do not have an active VIP pass. Type /vip to subscribe.")
            continue

        match = TX_HASH_RE.search(text)
        if match:
            tx_hash = match.group(0).lower()
            tx_digest = hashlib.sha256(tx_hash.encode()).hexdigest()

            if tx_digest in data["used_tx_hashes"]:
                send_msg(chat_id, "❌ This transaction hash has already been claimed.")
                continue

            ok, detail = verify_polygon_usdc(tx_hash)
            if not ok:
                send_msg(chat_id, detail)
                continue

            invite_link = create_vip_invite_link(user_id)
            if not invite_link:
                send_msg(
                    chat_id,
                    "⚠️ Payment verified, but the bot could not generate an invite link. "
                    "Please contact support with your Tx Hash.",
                )
                continue

            now = time.time()
            current_exp = data["subscribers"].get(user_id, now)
            new_exp = max(now, current_exp) + SUBSCRIPTION_DAYS * 86400

            data["used_tx_hashes"].append(tx_digest)
            data["subscribers"][user_id] = new_exp

            send_msg(
                chat_id,
                f"🎉 <b>PAYMENT CONFIRMED!</b>\n\n"
                f"{detail}\n"
                f"👉 Join the VIP channel using your private 1-time invite link:\n"
                f"{invite_link}",
            )
            print(f"Activated VIP for user {user_id}")
        else:
            send_msg(
                chat_id,
                "Type /vip to see subscription details, or paste your Polygon Tx Hash (<code>0x...</code>) to verify payment.",
            )

    cleanup_expired_subscribers(data)
    save_payments(data)


if __name__ == "__main__":
    main()
