#!/usr/bin/env python3
"""TG 群管机器人：自动审批 + CAS 共享黑名单 + 入群算术验证 + 防刷屏。

零第三方依赖（只用 Python 标准库），任意 VPS 上 python3 直接跑。
配置全部走环境变量，不写死任何账号/群/机器：

  BOT_TOKEN             必填，BotFather 给的 token（不要发到聊天里）
  VERIFY_MODE           可选，group=群内验证（默认），private=私信验证（群里只留审核卡片）
  GROUP_IDS             可选，逗号分隔的群 ID 白名单；不填 = 机器人所在的所有群都管
  CAPTCHA_TIMEOUT       可选，验证超时秒数，默认 300，超时踢出/拒绝（可重新申请）
  CAPTCHA_MAX           可选，算术题两个加数的上限，默认 30（推荐 25）
  WELCOME_TEXT          可选，欢迎语，{name} 替换为新人提及
  WELCOME_DELETE_SECONDS 可选，欢迎语多少秒后自动删，默认 30（现行 10），0=不删
  FLOOD_LIMIT           可选，FLOOD_WINDOW 秒内超过几条触发禁言，默认 6
  FLOOD_WINDOW          可选，默认 10 秒
  FLOOD_MUTE_MINUTES    可选，刷屏禁言分钟数，默认 5
  CAS_CHECK             可选，1=查 CAS 共享黑名单（默认开），0=关
  STATE_FILE            可选，待验证状态持久化文件，默认 /opt/tg-guard/state.json

机器人须在群里是管理员，且有「删除消息」+「限制成员」+「通过链接邀请用户」权限，
群须开「批准新成员」。注意：用长轮询 getUpdates，同一个 token 只能跑一个实例，
不要和青龙通知共用同一个 bot（通知 bot 另建一个）。
"""
import json
import os
import random
import re
import sys
import time
import urllib.parse
import urllib.request
import threading
from concurrent.futures import ThreadPoolExecutor
from collections import defaultdict, deque

TOKEN = os.environ.get("BOT_TOKEN", "").strip()
GROUP_IDS = {int(x) for x in os.environ.get("GROUP_IDS", "").split(",") if x.strip()}
EXTRA_WORDS = [w.strip() for w in os.environ.get("BLACKLIST", "").split(",") if w.strip()]
CAPTCHA_TIMEOUT = int(os.environ.get("CAPTCHA_TIMEOUT", "300"))
FLOOD_LIMIT = int(os.environ.get("FLOOD_LIMIT", "6"))
FLOOD_MUTE_MINUTES = int(os.environ.get("FLOOD_MUTE_MINUTES", "5"))
FLOOD_WINDOW = int(os.environ.get("FLOOD_WINDOW", "10"))
WARN_LIMIT = int(os.environ.get("WARN_LIMIT", "3"))
MUTE_HOURS = int(os.environ.get("MUTE_HOURS", "24"))
CAS_CHECK = os.environ.get("CAS_CHECK", "1") == "1"
SPAM_BAN_DAYS = int(os.environ.get("SPAM_BAN_DAYS", "3650"))  # 垃圾广告封禁天数，0=只警告不封
SPAM_BAN_COUNT = int(os.environ.get("SPAM_BAN_COUNT", "5"))   # 连续发几条垃圾才封，正常消息清零

DEFAULT_WORDS = ["刷单", "兼职日结", "usdt兑换", "博彩", "棋牌", "代充", "低价会员", "加微信", "加vx"]
LINK_RE = re.compile(r"(https?://|t\.me/|telegram\.me/|www\.)", re.I)

API = f"https://api.telegram.org/bot{TOKEN}"

pending = {}          # (chat_id, user_id) -> {"answer": int, "msg_id": int, "deadline": float}
verify_pending = {}   # 私信验证: (chat_id, user_id) -> {"answer","card_id","name","deadline"}
verified_ok = {}      # (chat_id, user_id) -> 过期时间，私信验证通过后进群不再出题
BOT_USERNAME = ""
VERIFY_MODE = os.environ.get("VERIFY_MODE", "group")  # group=群内验证 private=私信验证
deletions = []        # [(删除时间, chat_id, msg_id)] 欢迎语等定时删除
STATE_FILE = os.environ.get("STATE_FILE", "/opt/tg-guard/state.json")
_state_lock = threading.Lock()


def save_state():
    try:
        with _state_lock:
            data = {"pending": [[c, u, v] for (c, u), v in pending.items()],
                    "verify_pending": [[c, u, v] for (c, u), v in verify_pending.items()],
                    "verified_ok": [[c, u, t] for (c, u), t in verified_ok.items()],
                    "deletions": deletions}
            tmp = STATE_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(data, f)
            os.replace(tmp, STATE_FILE)
    except Exception as e:
        print(f"[state] 保存失败: {e}", flush=True)


def load_state():
    try:
        with open(STATE_FILE) as f:
            data = json.load(f)
        for c, u, v in data.get("pending", []):
            pending[(c, u)] = v
        for c, u, v in data.get("verify_pending", []):
            verify_pending[(c, u)] = v
        for c, u, t in data.get("verified_ok", []):
            verified_ok[(c, u)] = t
        deletions.extend(tuple(x) for x in data.get("deletions", []))
        if pending:
            print(f"[state] 恢复 {len(pending)} 个待验证", flush=True)
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"[state] 读取失败: {e}", flush=True)


_join_lock = threading.Lock()
_joining = set()      # 正在处理入群的 (chat_id, user_id)，防并发重复出题
warns = defaultdict(int)        # (chat_id, user_id) -> 警告次数
spam_streak = defaultdict(int)  # (chat_id, user_id) -> 连续垃圾条数
flood = defaultdict(deque)      # (chat_id, user_id) -> 最近消息时间戳
admin_cache = {}      # chat_id -> (过期时间, {admin_id,...})


def call(method, **params):
    data = urllib.parse.urlencode(
        {k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in params.items()}
    ).encode()
    req = urllib.request.Request(f"{API}/{method}", data=data)
    try:
        with urllib.request.urlopen(req, timeout=35) as r:
            return json.loads(r.read())
    except Exception as e:
        print(f"[api] {method} 失败: {e}", flush=True)
        return {"ok": False}


def is_admin(chat_id, user_id):
    now = time.time()
    exp, ids = admin_cache.get(chat_id, (0, set()))
    if now > exp:
        res = call("getChatAdministrators", chat_id=chat_id)
        ids = {m["user"]["id"] for m in res.get("result", [])} if res.get("ok") else set()
        admin_cache[chat_id] = (now + 300, ids)
    return user_id in ids


_cas_cache = {}  # user_id -> (过期时间, 是否命中)


def cas_banned(user_id):
    """查 Combot CAS 共享黑名单（缓存 1 小时）；接口异常时放行，不误伤。"""
    if not CAS_CHECK:
        return False
    exp, hit = _cas_cache.get(user_id, (0, False))
    if time.time() < exp:
        return hit
    try:
        url = f"https://api.cas.chat/check?user_id={user_id}"
        with urllib.request.urlopen(url, timeout=3) as r:
            hit = bool(json.loads(r.read()).get("ok"))
    except Exception:
        return False
    _cas_cache[user_id] = (time.time() + 3600, hit)
    return hit


def restrict(chat_id, user_id, until=None):
    perms = {"can_send_messages": False, "can_send_audios": False, "can_send_documents": False,
             "can_send_photos": False, "can_send_videos": False, "can_send_video_notes": False,
             "can_send_voice_notes": False, "can_send_polls": False,
             "can_send_other_messages": False, "can_add_web_page_previews": False}
    params = dict(chat_id=chat_id, user_id=user_id, permissions=perms)
    if until:
        params["until_date"] = int(until)
    call("restrictChatMember", **params)


def unrestrict(chat_id, user_id):
    perms = {"can_send_messages": True, "can_send_audios": True, "can_send_documents": True,
             "can_send_photos": True, "can_send_videos": True, "can_send_video_notes": True,
             "can_send_voice_notes": True, "can_send_polls": True,
             "can_send_other_messages": True, "can_add_web_page_previews": True}
    call("restrictChatMember", chat_id=chat_id, user_id=user_id, permissions=perms)


def kick(chat_id, user_id):
    """踢出但不封禁：ban 后立刻 unban，对方可以重新入群再验证。"""
    call("banChatMember", chat_id=chat_id, user_id=user_id)
    call("unbanChatMember", chat_id=chat_id, user_id=user_id, only_if_banned=True)


def make_question(uid, name, prefix=""):
    top = int(os.environ.get("CAPTCHA_MAX", "30"))
    a, b = random.randint(2, top), random.randint(2, top)
    answer = a + b
    options = {answer}
    while len(options) < 4:
        options.add(answer + random.choice([-5, -3, -2, -1, 1, 2, 3, 5, 10]))
    buttons = [[{"text": str(o), "callback_data": f"cap:{uid}:{o}"} for o in sorted(options)]]
    safe = name.replace("[", "").replace("]", "")
    text = (f"{prefix}欢迎 [{safe}](tg://user?id={uid})！请在 {CAPTCHA_TIMEOUT // 60} 分钟内回答：{a} + {b} = ?\n"
            f"答对才能发言，答错或超时将被移出（可退群重新加入）。")
    return text, buttons, answer


def start_captcha(chat_id, user):
    uid = user["id"]
    restrict(chat_id, uid, until=time.time() + CAPTCHA_TIMEOUT + 120)
    name = user.get("first_name", "新成员")
    text, buttons, answer = make_question(uid, name)
    res = call("sendMessage", chat_id=chat_id, text=text, parse_mode="Markdown",
               reply_markup={"inline_keyboard": buttons})
    msg_id = res.get("result", {}).get("message_id")
    pending[(chat_id, uid)] = {"answer": answer, "msg_id": msg_id, "name": name,
                               "attempts": 0,
                               "deadline": time.time() + CAPTCHA_TIMEOUT}
    save_state()
    print(f"[captcha] chat={chat_id} user={uid} 待验证", flush=True)


def handle_join(chat_id, user):
    if user.get("is_bot"):
        return
    key = (chat_id, user["id"])
    if VERIFY_MODE == "private":
        return  # 私信模式不在群里出题，避免验证通过后又来一道
    with _join_lock:
        if key in pending or key in _joining:
            return
        _joining.add(key)
    try:
        if cas_banned(user["id"]):
            print(f"[cas] chat={chat_id} user={user['id']} 在共享黑名单，直接封禁", flush=True)
            call("banChatMember", chat_id=chat_id, user_id=user["id"])
            return
        start_captcha(chat_id, user)
    finally:
        with _join_lock:
            _joining.discard(key)


def on_new_members(msg):
    chat_id = msg["chat"]["id"]
    for user in msg.get("new_chat_members", []):
        handle_join(chat_id, user)


def on_join_request(upd):
    chat = upd.get("chat", {})
    if chat.get("type") not in ("group", "supergroup"):
        return
    chat_id = chat["id"]
    if GROUP_IDS and chat_id not in GROUP_IDS:
        return
    user = upd.get("from") or {}
    if not user.get("id") or user.get("is_bot"):
        return
    uid = user["id"]
    # upd["date"] 是 Telegram 记录的申请时刻：和收到时刻一比，
    # 就能分清是 Telegram 推送慢还是机器人处理慢，不用人工记时间
    req_date = upd.get("date")
    if req_date:
        push_delay = time.time() - req_date
        print(f"[join-req] chat={chat_id} user={uid} 收到申请，"
              f"Telegram推送耗时 {push_delay:.1f}s", flush=True)
    else:
        print(f"[join-req] chat={chat_id} user={uid} 收到申请", flush=True)
    if VERIFY_MODE == "private" and (chat_id, uid) not in verify_pending:
        pass  # 私信模式先发卡片，CAS 后台查，不拖慢卡片
    elif cas_banned(uid):
        print(f"[cas] chat={chat_id} user={uid} 申请入群命中黑名单，拒绝", flush=True)
        call("declineChatJoinRequest", chat_id=chat_id, user_id=uid)
        return
    if VERIFY_MODE != "private":
        call("approveChatJoinRequest", chat_id=chat_id, user_id=uid)
        print(f"[join] chat={chat_id} user={uid} 申请已自动通过", flush=True)
        return
    # 私信验证模式：群里只发审核卡片，新人去私信答题
    # 先认领再发卡片：同一申请并发/重复推送时只发一张卡片
    with _join_lock:
        if (chat_id, uid) in verify_pending or (chat_id, uid) in _joining:
            return
        _joining.add((chat_id, uid))
    try:
        _send_verify_card(chat_id, uid, user)
    finally:
        with _join_lock:
            _joining.discard((chat_id, uid))


def _send_verify_card(chat_id, uid, user):
    name = user.get("first_name", "新成员")
    safe = name.replace("[", "").replace("]", "")
    link = f"https://t.me/{BOT_USERNAME}?start=v_{chat_id}_{uid}"
    buttons = [
        [{"text": "👉 点击这里私信验证 👈", "url": link}],
        [{"text": "通过", "callback_data": f"adm:ok:{chat_id}:{uid}"},
         {"text": "拒绝", "callback_data": f"adm:no:{chat_id}:{uid}"},
         {"text": "拒绝并举报骚扰", "callback_data": f"adm:ban:{chat_id}:{uid}"}],
    ]
    t0 = time.time()
    res = call("sendMessage", chat_id=chat_id, parse_mode="Markdown",
               text=(f"👋 欢迎 [{safe}](tg://user?id={uid}) 申请加入群组！\n"
                     f"⚠️ *请点击下方按钮，在私信中完成验证*\n"
                     f"⏰ {CAPTCHA_TIMEOUT // 60} 分钟内未验证将拒绝申请"),
               reply_markup={"inline_keyboard": buttons})
    card_id = res.get("result", {}).get("message_id")
    verify_pending[(chat_id, uid)] = {"answer": None, "card_id": card_id, "name": name,
                                      "deadline": time.time() + CAPTCHA_TIMEOUT}
    save_state()
    print(f"[verify] chat={chat_id} user={uid} 已发审核卡片，待私信验证，"
          f"发卡耗时 {time.time() - t0:.1f}s", flush=True)
    def _cas_check():
        if cas_banned(uid) and (chat_id, uid) in verify_pending:
            print(f"[cas] chat={chat_id} user={uid} 申请入群命中黑名单，拒绝", flush=True)
            finish_verify(chat_id, uid, False, "CAS黑名单")
    threading.Thread(target=_cas_check, daemon=True).start()


def on_private_start(msg):
    """私信 /start v_<chat>_<user>：出题。"""
    user = msg.get("from") or {}
    uid = user.get("id")
    text = (msg.get("text") or "").strip()
    parts = text.split()
    if len(parts) < 2 or not parts[1].startswith("v_"):
        call("sendMessage", chat_id=msg["chat"]["id"],
             text="你好，我是群管机器人。申请加入群组后，点群里的「在私信中验证」按钮来这里答题。")
        return
    try:
        _, chat_id, target = parts[1].split("_")
        chat_id, target = int(chat_id), int(target)
    except ValueError:
        return
    if target != uid:
        call("sendMessage", chat_id=msg["chat"]["id"], text="这不是你的验证链接。")
        return
    state = verify_pending.get((chat_id, uid))
    if not state:
        call("sendMessage", chat_id=msg["chat"]["id"],
             text="没有待验证的申请，可能已过期或已处理，请重新申请加入群组。")
        return
    # 重复点私信按钮时发同一道题，旧按钮也仍然有效，不换题把人绕晕
    if state.get("answer") is None or "a" not in state:
        top = int(os.environ.get("CAPTCHA_MAX", "30"))
        a, b = random.randint(2, top), random.randint(2, top)
        answer = a + b
        options = {answer}
        while len(options) < 4:
            options.add(answer + random.choice([-5, -3, -2, -1, 1, 2, 3, 5, 10]))
        state.update({"a": a, "b": b, "answer": answer, "options": sorted(options)})
        save_state()
    a, b = state["a"], state["b"]
    buttons = [[{"text": str(o), "callback_data": f"pv:{chat_id}:{uid}:{o}"}
                for o in state["options"]]]
    call("sendMessage", chat_id=msg["chat"]["id"],
         text=f"入群验证：{a} + {b} = ?\n答对自动放行，答错或超时拒绝申请。",
         reply_markup={"inline_keyboard": buttons})


def group_link(chat_id):
    res = call("getChat", chat_id=chat_id)
    username = res.get("result", {}).get("username")
    if username:
        return f"https://t.me/{username}"
    return f"https://t.me/c/{str(chat_id).replace('-100', '', 1)}/1"


_finish_lock = threading.Lock()


def finish_verify(chat_id, uid, ok, reason):
    # 原子认领：答题/管理员按钮/CAS后台/超时可能同时触发，只让第一个真正执行，
    # 后到的直接返回，避免「已放行」之后又被拒绝之类的状态串扰。
    with _finish_lock:
        state = verify_pending.pop((chat_id, uid), None)
    if state is None:
        return False
    if state and state.get("card_id"):
        call("deleteMessage", chat_id=chat_id, message_id=state["card_id"])
    if ok:
        verified_ok[(chat_id, uid)] = time.time() + 600
        call("approveChatJoinRequest", chat_id=chat_id, user_id=uid)
        name = (state or {}).get("name", "新成员")
        safe = name.replace("[", "").replace("]", "")
        welcome = os.environ.get(
            "WELCOME_TEXT", "🎉 欢迎 {name} 加入本群！验证通过，可以发言了，请遵守群规，禁止广告。")
        res = call("sendMessage", chat_id=chat_id, parse_mode="Markdown",
                   text=welcome.format(name=f"[{safe}](tg://user?id={uid})"))
        wmsg = res.get("result", {}).get("message_id")
        delay = int(os.environ.get("WELCOME_DELETE_SECONDS", "30"))
        if wmsg and delay > 0:
            deletions.append((time.time() + delay, chat_id, wmsg))
    else:
        call("declineChatJoinRequest", chat_id=chat_id, user_id=uid)
    save_state()
    print(f"[verify] chat={chat_id} user={uid} {'通过' if ok else '拒绝'}({reason})", flush=True)
    return True


def on_chat_member(upd):
    # 链接入群/审批入群有时不产生 new_chat_members 服务消息，靠这个兜底
    chat = upd.get("chat", {})
    if chat.get("type") not in ("group", "supergroup"):
        return
    chat_id = chat["id"]
    if GROUP_IDS and chat_id not in GROUP_IDS:
        return
    old_status = (upd.get("old_chat_member") or {}).get("status")
    new = upd.get("new_chat_member") or {}
    if old_status in ("left", "kicked") and new.get("status") in ("member", "restricted"):
        handle_join(chat_id, new.get("user") or {})


def on_callback(cb):
    data = cb.get("data", "")
    if data.startswith("pv:"):
        _, chat_id, target, chosen = data.split(":")
        chat_id, target, chosen = int(chat_id), int(target), int(chosen)
        if cb["from"]["id"] != target:
            call("answerCallbackQuery", callback_query_id=cb["id"], text="这不是你的验证题")
            return
        state = verify_pending.get((chat_id, target))
        if not state or state.get("answer") is None:
            call("answerCallbackQuery", callback_query_id=cb["id"],
                 text="验证已过期，请重新申请", show_alert=True)
            return
        if chosen == state["answer"]:
            call("answerCallbackQuery", callback_query_id=cb["id"], text="验证通过 ✅")
            call("sendMessage", chat_id=cb["message"]["chat"]["id"],
                 text="✅ 验证通过，已放行进群，点击下方按钮返回群组。",
                 reply_markup={"inline_keyboard": [[
                     {"text": "👉 点击返回群组", "url": group_link(chat_id)}]]})
            finish_verify(chat_id, target, True, "私信答对")
        else:
            call("answerCallbackQuery", callback_query_id=cb["id"],
                 text="答错了，申请已被拒绝", show_alert=True)
            call("sendMessage", chat_id=cb["message"]["chat"]["id"],
                 text="❌ 答错了，申请已被拒绝，可重新申请加入。")
            finish_verify(chat_id, target, False, "私信答错")
        return
    if data.startswith("adm:"):
        _, action, chat_id, target = data.split(":")
        chat_id, target = int(chat_id), int(target)
        if not is_admin(chat_id, cb["from"]["id"]):
            call("answerCallbackQuery", callback_query_id=cb["id"],
                 text="只有管理员可以操作", show_alert=True)
            return
        if action == "ok":
            call("answerCallbackQuery", callback_query_id=cb["id"], text="已通过 ✅")
            finish_verify(chat_id, target, True, "管理员通过")
        elif action == "ban":
            call("answerCallbackQuery", callback_query_id=cb["id"], text="已拒绝并封禁")
            finish_verify(chat_id, target, False, "管理员拒绝并举报")
            call("banChatMember", chat_id=chat_id, user_id=target)
        else:
            call("answerCallbackQuery", callback_query_id=cb["id"], text="已拒绝")
            finish_verify(chat_id, target, False, "管理员拒绝")
        return
    chat_id = cb["message"]["chat"]["id"]
    clicker = cb["from"]["id"]
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != "cap":
        return
    target, chosen = int(parts[1]), int(parts[2])
    if clicker != target:
        call("answerCallbackQuery", callback_query_id=cb["id"],
             text="这不是你的验证题", show_alert=False)
        return
    state = pending.get((chat_id, target))
    if not state:
        call("answerCallbackQuery", callback_query_id=cb["id"], text="验证已过期，请重新入群")
        return
    if chosen == state["answer"]:
        del pending[(chat_id, target)]
        unrestrict(chat_id, target)
        call("answerCallbackQuery", callback_query_id=cb["id"], text="验证通过 ✅")
        if state["msg_id"]:
            call("deleteMessage", chat_id=chat_id, message_id=state["msg_id"])
        welcome = os.environ.get(
            "WELCOME_TEXT", "🎉 欢迎 {name} 加入本群！验证通过，可以发言了，请遵守群规，禁止广告。")
        safe = state.get("name", "新成员").replace("[", "").replace("]", "")
        res = call("sendMessage", chat_id=chat_id, parse_mode="Markdown",
                   text=welcome.format(name=f"[{safe}](tg://user?id={target})"))
        wmsg = res.get("result", {}).get("message_id")
        delay = int(os.environ.get("WELCOME_DELETE_SECONDS", "30"))
        if wmsg and delay > 0:
            deletions.append((time.time() + delay, chat_id, wmsg))
        save_state()
        print(f"[captcha] chat={chat_id} user={target} 验证通过", flush=True)
    else:
        del pending[(chat_id, target)]
        call("answerCallbackQuery", callback_query_id=cb["id"],
             text="答错了，已被移出，请重新加入再验证", show_alert=True)
        if state["msg_id"]:
            call("deleteMessage", chat_id=chat_id, message_id=state["msg_id"])
        kick(chat_id, target)
        save_state()
        print(f"[captcha] chat={chat_id} user={target} 答错踢出", flush=True)


def check_spam(text):
    """返回命中原因或 None。纯函数，方便自测。"""
    if not text:
        return None
    if LINK_RE.search(text):
        return "发链接"
    low = text.lower()
    for w in DEFAULT_WORDS + EXTRA_WORDS:
        if w.lower() in low:
            return f"黑名单词「{w}」"
    return None


def punish(chat_id, user_id, reason):
    key = (chat_id, user_id)
    warns[key] += 1
    if warns[key] >= WARN_LIMIT:
        warns[key] = 0
        restrict(chat_id, user_id, until=time.time() + MUTE_HOURS * 3600)
        call("sendMessage", chat_id=chat_id,
             text=f"⚠️ 成员 {user_id} 因{reason}累计警告达 {WARN_LIMIT} 次，禁言 {MUTE_HOURS} 小时。")
        print(f"[mute] chat={chat_id} user={user_id} {reason}", flush=True)
    else:
        print(f"[warn] chat={chat_id} user={user_id} {reason} 第{warns[key]}次", flush=True)


def on_message(msg):
    chat = msg.get("chat", {})
    if chat.get("type") == "private":
        if (msg.get("text") or "").startswith("/start"):
            on_private_start(msg)
        return
    if chat.get("type") not in ("group", "supergroup"):
        return
    chat_id = chat["id"]
    if GROUP_IDS and chat_id not in GROUP_IDS:
        return
    if msg.get("new_chat_members"):
        on_new_members(msg)
        return
    user = msg.get("from") or {}
    uid = user.get("id")
    if not uid or user.get("is_bot"):
        return
    # 还在验证期的人不该能发言；万一权限没生效，直接删
    if (chat_id, uid) in pending:
        call("deleteMessage", chat_id=chat_id, message_id=msg["message_id"])
        return
    # 防刷屏：10 秒内超过 6 条禁言 5 分钟（管理员豁免）
    if is_admin(chat_id, uid):
        return
    limit, window, mute_min = FLOOD_LIMIT, FLOOD_WINDOW, FLOOD_MUTE_MINUTES
    now = time.time()
    dq = flood[(chat_id, uid)]
    dq.append(now)
    while dq and now - dq[0] > window:
        dq.popleft()
    if len(dq) > limit:
        dq.clear()
        restrict(chat_id, uid, until=now + mute_min * 60)
        safe = user.get("first_name", "成员").replace("[", "").replace("]", "")
        res = call("sendMessage", chat_id=chat_id, parse_mode="Markdown",
                   text=f"🔇 [{safe}](tg://user?id={uid}) 发送太频繁，禁言 {mute_min} 分钟。")
        nmsg = res.get("result", {}).get("message_id")
        if nmsg:
            deletions.append((now + 10, chat_id, nmsg))
            save_state()
        print(f"[flood] chat={chat_id} user={uid} {window}秒>{limit}条 禁言{mute_min}分钟", flush=True)


def sweep_timeouts():
    now = time.time()
    for (chat_id, uid), state in list(verify_pending.items()):
        if now > state["deadline"]:
            finish_verify(chat_id, uid, False, "私信验证超时")
    for item in list(deletions):
        if now > item[0]:
            deletions.remove(item)
            call("deleteMessage", chat_id=item[1], message_id=item[2])
    for (chat_id, uid), state in list(pending.items()):
        if now > state["deadline"]:
            del pending[(chat_id, uid)]
            if state["msg_id"]:
                call("deleteMessage", chat_id=chat_id, message_id=state["msg_id"])
            kick(chat_id, uid)
            save_state()
            print(f"[captcha] chat={chat_id} user={uid} 超时踢出", flush=True)


def sweep_loop():
    """独立线程每秒扫一次超时/定时删除。

    不能放在 getUpdates 长轮询后面扫：长轮询最长阻塞 30 秒，
    欢迎语「10 秒删除」、验证超时都会被拖到最多晚 30 秒才执行。
    """
    while True:
        time.sleep(1)
        try:
            sweep_timeouts()
        except Exception as e:
            print(f"[sweep] 出错: {e}", flush=True)


def main():
    if not TOKEN:
        sys.exit("缺少 BOT_TOKEN 环境变量")
    me = call("getMe")
    if not me.get("ok"):
        sys.exit("BOT_TOKEN 无效或网络不通")
    global BOT_USERNAME
    BOT_USERNAME = me["result"].get("username", "")
    load_state()
    print(f"已启动: @{me['result']['username']}，模式 {VERIFY_MODE}，验证超时 {CAPTCHA_TIMEOUT}s，"
          f"防刷屏 {FLOOD_WINDOW}s超{FLOOD_LIMIT}条禁言{FLOOD_MUTE_MINUTES}分钟，"
          f"CAS={'开' if CAS_CHECK else '关'}", flush=True)
    def dispatch(upd):
        try:
            if "message" in upd:
                on_message(upd["message"])
            elif "callback_query" in upd:
                on_callback(upd["callback_query"])
            elif "chat_member" in upd:
                on_chat_member(upd["chat_member"])
            elif "chat_join_request" in upd:
                on_join_request(upd["chat_join_request"])
        except Exception as e:
            print(f"[handle] 出错: {e}", flush=True)

    pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="tg")
    threading.Thread(target=sweep_loop, daemon=True, name="tg-sweep").start()
    offset = 0
    while True:
        res = call("getUpdates", offset=offset, timeout=30,
                   allowed_updates=["message", "callback_query", "chat_member",
                                    "chat_join_request"])
        if res.get("ok"):
            for upd in res["result"]:
                offset = upd["update_id"] + 1
                pool.submit(dispatch, upd)
        else:
            time.sleep(5)


if __name__ == "__main__":
    main()
