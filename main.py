"""
MegaApp Bot 授權伺服器
部署在 Render Free tier
管理員透過 Telegram Bot 管理授權金鑰
"""
import json, os, secrets, sqlite3, string, threading, time
import urllib.request, ssl
from datetime import datetime, timedelta
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
import uvicorn

# ── 環境變數 ──────────────────────────────────────────────────
ADMIN_BOT_TOKEN = os.environ.get("ADMIN_BOT_TOKEN", "")   # 後台管理 Bot Token
ADMIN_CHAT_ID   = os.environ.get("ADMIN_CHAT_ID", "")     # 你的 Telegram Chat ID
DB_PATH         = "licenses.db"

_TG_SSL = ssl.create_default_context()
_TG_SSL.check_hostname = False
_TG_SSL.verify_mode   = ssl.CERT_NONE

# ── 資料庫 ────────────────────────────────────────────────────
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with get_db() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS licenses (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                key         TEXT UNIQUE NOT NULL,
                telegram_id TEXT NOT NULL,
                tier        TEXT NOT NULL,
                proxy       TEXT DEFAULT '',
                created_at  TEXT NOT NULL,
                expires_at  TEXT NOT NULL,
                active      INTEGER DEFAULT 1,
                note        TEXT DEFAULT ''
            )
        """)
        db.commit()

def gen_key():
    chars = string.ascii_uppercase + string.digits
    parts = [''.join(secrets.choice(chars) for _ in range(4)) for _ in range(3)]
    return f"MEGA-{'-'.join(parts)}"

# ── FastAPI ───────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    if ADMIN_BOT_TOKEN:
        threading.Thread(target=_setup_webhook, daemon=True).start()
    yield

app = FastAPI(lifespan=lifespan)

def _setup_webhook():
    time.sleep(3)
    render_url = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")
    if not render_url or not ADMIN_BOT_TOKEN:
        return
    url  = f"https://api.telegram.org/bot{ADMIN_BOT_TOKEN}/setWebhook"
    data = json.dumps({"url": f"{render_url}/tg"}).encode()
    try:
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10, context=_TG_SSL):
            print(f"✅ Webhook 設定成功：{render_url}/tg")
    except Exception as e:
        print(f"⚠️ Webhook 設定失敗：{e}")

# ── 授權驗證 API ──────────────────────────────────────────────
@app.get("/health")
def health():
    return {"status": "ok", "time": datetime.now().isoformat()}

@app.post("/verify")
async def verify_license(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"valid": False, "message": "請求格式錯誤"}, status_code=400)

    key   = body.get("key", "").strip().upper()
    tg_id = str(body.get("telegram_id", "")).strip()

    if not key:
        return JSONResponse({"valid": False, "message": "未提供授權金鑰"})

    with get_db() as db:
        row = db.execute("SELECT * FROM licenses WHERE key=?", (key,)).fetchone()

    if not row:
        return JSONResponse({"valid": False, "message": "授權金鑰不存在，請確認輸入正確"})
    if not row["active"]:
        return JSONResponse({"valid": False, "message": "授權已被停用，請聯絡服務商"})

    expires = datetime.fromisoformat(row["expires_at"])
    if datetime.now() > expires:
        return JSONResponse({"valid": False, "message": "授權已到期，請聯絡服務商續約"})

    if tg_id and row["telegram_id"] and tg_id != str(row["telegram_id"]):
        return JSONResponse({"valid": False, "message": "Telegram 帳號不符，授權不可轉讓給他人"})

    days_left = (expires - datetime.now()).days
    return JSONResponse({
        "valid":     True,
        "tier":      row["tier"],
        "expires":   row["expires_at"][:10],
        "days_left": days_left,
        "proxy":     row["proxy"] or ""
    })

# ── Telegram 管理 Bot ─────────────────────────────────────────
def tg_reply(chat_id, text):
    if not ADMIN_BOT_TOKEN:
        return
    url  = f"https://api.telegram.org/bot{ADMIN_BOT_TOKEN}/sendMessage"
    data = json.dumps({
        "chat_id":    chat_id,
        "text":       text,
        "parse_mode": "HTML"
    }).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10, context=_TG_SSL):
            pass
    except Exception:
        pass

@app.post("/tg")
async def tg_webhook(request: Request):
    try:
        body = await request.json()
    except Exception:
        return {"ok": True}

    msg = body.get("message") or body.get("edited_message")
    if not msg:
        return {"ok": True}

    chat_id = str(msg["chat"]["id"])
    text    = msg.get("text", "").strip()

    if chat_id != str(ADMIN_CHAT_ID):
        tg_reply(chat_id, "⛔ 未授權，此 Bot 僅限管理員使用")
        return {"ok": True}

    _handle_cmd(chat_id, text)
    return {"ok": True}

def _handle_cmd(chat_id, text):
    parts = text.split()
    if not parts:
        return
    cmd = parts[0]

    # ── /新增 [方案] [天數] [TG_ID] [代理(選填)] ──────────────
    if cmd == "/新增":
        if len(parts) < 4:
            tg_reply(chat_id, (
                "❌ 格式錯誤\n\n"
                "✅ 正確格式：\n"
                "<code>/新增 基本版 30 Telegram_ID</code>\n"
                "<code>/新增 VIP版 30 Telegram_ID http://代理位址</code>\n\n"
                "方案選項：基本版 / 標準版 / VIP版"
            ))
            return
        tier = parts[1]
        if tier not in ("基本版", "標準版", "VIP版"):
            tg_reply(chat_id, "❌ 方案必須是：基本版 / 標準版 / VIP版")
            return
        try:
            days = int(parts[2])
        except ValueError:
            tg_reply(chat_id, "❌ 天數必須是數字（例：30）")
            return
        tg_id = parts[3]
        proxy = parts[4] if len(parts) > 4 else ""
        key   = gen_key()
        now   = datetime.now()
        exp   = now + timedelta(days=days)
        with get_db() as db:
            db.execute(
                "INSERT INTO licenses (key, telegram_id, tier, proxy, created_at, expires_at) VALUES (?,?,?,?,?,?)",
                (key, tg_id, tier, proxy, now.isoformat(), exp.isoformat())
            )
            db.commit()
        msg = (
            f"✅ <b>授權建立成功</b>\n\n"
            f"🔑 金鑰：<code>{key}</code>\n"
            f"📦 方案：{tier}\n"
            f"👤 TG ID：{tg_id}\n"
            f"📅 到期：{exp.strftime('%Y-%m-%d')}（{days} 天）"
        )
        if proxy:
            msg += f"\n🌐 代理：已設定"
        tg_reply(chat_id, msg)

    # ── /吊銷 [金鑰] ──────────────────────────────────────────
    elif cmd == "/吊銷":
        if len(parts) < 2:
            tg_reply(chat_id, "❌ 格式：<code>/吊銷 MEGA-XXXX-XXXX-XXXX</code>")
            return
        key = parts[1].upper()
        with get_db() as db:
            cur = db.execute("UPDATE licenses SET active=0 WHERE key=?", (key,))
            db.commit()
        tg_reply(chat_id, f"✅ 已吊銷：<code>{key}</code>（Bot 下次啟動即失效）" if cur.rowcount else "❌ 金鑰不存在")

    # ── /啟用 [金鑰] ──────────────────────────────────────────
    elif cmd == "/啟用":
        if len(parts) < 2:
            tg_reply(chat_id, "❌ 格式：<code>/啟用 MEGA-XXXX-XXXX-XXXX</code>")
            return
        key = parts[1].upper()
        with get_db() as db:
            cur = db.execute("UPDATE licenses SET active=1 WHERE key=?", (key,))
            db.commit()
        tg_reply(chat_id, f"✅ 已重新啟用：<code>{key}</code>" if cur.rowcount else "❌ 金鑰不存在")

    # ── /續約 [金鑰] [天數] ───────────────────────────────────
    elif cmd == "/續約":
        if len(parts) < 3:
            tg_reply(chat_id, "❌ 格式：<code>/續約 MEGA-XXXX-XXXX-XXXX 30</code>")
            return
        key = parts[1].upper()
        try:
            days = int(parts[2])
        except ValueError:
            tg_reply(chat_id, "❌ 天數必須是數字")
            return
        with get_db() as db:
            row = db.execute("SELECT expires_at FROM licenses WHERE key=?", (key,)).fetchone()
            if not row:
                tg_reply(chat_id, "❌ 金鑰不存在")
                return
            old_exp = datetime.fromisoformat(row["expires_at"])
            base    = max(old_exp, datetime.now())
            new_exp = base + timedelta(days=days)
            db.execute("UPDATE licenses SET expires_at=?, active=1 WHERE key=?", (new_exp.isoformat(), key))
            db.commit()
        tg_reply(chat_id, (
            f"✅ <b>續約成功</b>\n\n"
            f"金鑰：<code>{key}</code>\n"
            f"新到期：{new_exp.strftime('%Y-%m-%d')}（延長 {days} 天）"
        ))

    # ── /更新代理 [金鑰] [新代理] ─────────────────────────────
    elif cmd == "/更新代理":
        if len(parts) < 3:
            tg_reply(chat_id, "❌ 格式：<code>/更新代理 MEGA-XXXX-XXXX-XXXX http://新代理</code>")
            return
        key   = parts[1].upper()
        proxy = parts[2]
        with get_db() as db:
            cur = db.execute("UPDATE licenses SET proxy=? WHERE key=?", (proxy, key))
            db.commit()
        tg_reply(chat_id, f"✅ 代理已更新：<code>{key}</code>" if cur.rowcount else "❌ 金鑰不存在")

    # ── /查詢 [金鑰] ──────────────────────────────────────────
    elif cmd == "/查詢":
        if len(parts) < 2:
            tg_reply(chat_id, "❌ 格式：<code>/查詢 MEGA-XXXX-XXXX-XXXX</code>")
            return
        key = parts[1].upper()
        with get_db() as db:
            row = db.execute("SELECT * FROM licenses WHERE key=?", (key,)).fetchone()
        if not row:
            tg_reply(chat_id, "❌ 金鑰不存在")
            return
        exp       = datetime.fromisoformat(row["expires_at"])
        days_left = (exp - datetime.now()).days
        status    = "✅ 啟用中" if row["active"] else "❌ 已停用"
        exp_str   = (f"{exp.strftime('%Y-%m-%d')} (剩 {days_left} 天)"
                     if days_left >= 0 else f"{exp.strftime('%Y-%m-%d')} ⚠️ 已過期")
        tg_reply(chat_id, (
            f"🔍 <b>授權查詢</b>\n\n"
            f"金鑰：<code>{row['key']}</code>\n"
            f"方案：{row['tier']}\n"
            f"TG ID：{row['telegram_id']}\n"
            f"到期：{exp_str}\n"
            f"狀態：{status}\n"
            f"代理：{'已設定' if row['proxy'] else '未設定'}"
        ))

    # ── /列表 ─────────────────────────────────────────────────
    elif cmd == "/列表":
        with get_db() as db:
            rows = db.execute(
                "SELECT * FROM licenses ORDER BY active DESC, expires_at"
            ).fetchall()
        if not rows:
            tg_reply(chat_id, "📋 目前無任何授權")
            return
        now   = datetime.now()
        lines = ["📋 <b>全部授權列表</b>\n"]
        for r in rows:
            exp       = datetime.fromisoformat(r["expires_at"])
            days_left = (exp - now).days
            icon      = "✅" if r["active"] and days_left >= 0 else "❌"
            day_str   = f"{days_left}天" if days_left >= 0 else "已過期"
            lines.append(f"{icon} <code>{r['key']}</code>\n   {r['tier']} | {day_str} | TG:{r['telegram_id']}")
        tg_reply(chat_id, "\n".join(lines))

    # ── /匯出 ─────────────────────────────────────────────────
    elif cmd == "/匯出":
        with get_db() as db:
            rows = db.execute("SELECT * FROM licenses").fetchall()
        data = [dict(r) for r in rows]
        export_json = json.dumps(data, ensure_ascii=False, indent=2)
        tg_reply(chat_id, f"📦 <b>資料備份（共 {len(data)} 筆）</b>\n儲存以下內容以備份：\n\n<code>{export_json[:3500]}</code>")
        if len(export_json) > 3500:
            tg_reply(chat_id, f"（資料過長，餘下部分）\n<code>{export_json[3500:]}</code>")

    # ── /說明 ─────────────────────────────────────────────────
    elif cmd in ("/說明", "/help", "/start"):
        tg_reply(chat_id, (
            "🤖 <b>MegaBot 後台管理指令</b>\n\n"
            "<b>新增授權</b>\n"
            "<code>/新增 基本版 30 TG_ID</code>\n"
            "<code>/新增 VIP版 30 TG_ID http://代理</code>\n\n"
            "<b>管理授權</b>\n"
            "<code>/吊銷 MEGA-XXXX-XXXX-XXXX</code>\n"
            "<code>/啟用 MEGA-XXXX-XXXX-XXXX</code>\n"
            "<code>/續約 MEGA-XXXX-XXXX-XXXX 30</code>\n"
            "<code>/更新代理 MEGA-XXXX-XXXX-XXXX http://新代理</code>\n\n"
            "<b>查詢</b>\n"
            "<code>/查詢 MEGA-XXXX-XXXX-XXXX</code>\n"
            "<code>/列表</code>  ← 全部授權\n"
            "<code>/匯出</code>  ← 備份資料\n\n"
            "⚠️ 吊銷後客戶 Bot 下次啟動就失效"
        ))

    else:
        tg_reply(chat_id, "❓ 未知指令，輸入 /說明 查看所有指令")

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
