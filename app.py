import json
import os
import sqlite3
import secrets
from datetime import datetime
from typing import Generator, List, Dict

import requests
from dotenv import load_dotenv
from flask import Flask, Response, g, jsonify, request, send_from_directory, session, stream_with_context
from werkzeug.security import check_password_hash, generate_password_hash


load_dotenv()
load_dotenv(os.path.join(os.path.abspath(os.path.dirname(__file__)), "key.env"), override=False)

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
DB_PATH = os.path.join(BASE_DIR, "moodark.db")
ZHIPU_BASE_URL = os.getenv("ZHIPU_BASE_URL", "https://open.bigmodel.cn/api/paas/v4")
ZHIPU_API_KEY = os.getenv("ZHIPU_API_KEY", "")
ZHIPU_MODEL = os.getenv("ZHIPU_MODEL", "glm-5.1")

app = Flask(__name__)
app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", "")
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = os.getenv("COOKIE_SECURE", "0") == "1"

SECURITY_QUESTIONS = [
    {"id": 1, "text": "你的小学名称是什么？"},
    {"id": 2, "text": "你的第一个宠物名字是什么？"},
    {"id": 3, "text": "你母亲的生日月份是？"},
    {"id": 4, "text": "你最喜欢的一本书是什么？"},
    {"id": 5, "text": "你第一次旅行去的城市是？"},
]


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        g.db = conn
    return g.db


@app.teardown_appcontext
def close_db(_error: Exception | None) -> None:
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db() -> None:
    db = get_db()
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            nickname TEXT NOT NULL DEFAULT '',
            password_hash TEXT NOT NULL,
            security_question_id INTEGER,
            security_answer_hash TEXT,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS chat_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS chat_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_key TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS diaries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            diary_date TEXT NOT NULL,
            mood INTEGER NOT NULL,
            tags_json TEXT NOT NULL DEFAULT '[]',
            content TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(user_id, diary_date),
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS treeholes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            mood TEXT NOT NULL,
            visibility TEXT NOT NULL DEFAULT 'public',
            content TEXT NOT NULL,
            hugs INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS treehole_replies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            post_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            reply_text TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY (post_id) REFERENCES treeholes(id),
            FOREIGN KEY (user_id) REFERENCES users(id)
        );
        """
    )
    cols = {row["name"] for row in db.execute("PRAGMA table_info(users)").fetchall()}
    if "nickname" not in cols:
        db.execute("ALTER TABLE users ADD COLUMN nickname TEXT NOT NULL DEFAULT ''")
    if "security_question_id" not in cols:
        db.execute("ALTER TABLE users ADD COLUMN security_question_id INTEGER")
    if "security_answer_hash" not in cols:
        db.execute("ALTER TABLE users ADD COLUMN security_answer_hash TEXT")
    db.commit()


def current_user_id() -> int | None:
    uid = session.get("user_id")
    if isinstance(uid, int):
        return uid
    return None


def require_login_user_id():
    uid = current_user_id()
    if not uid:
        return None, (jsonify({"error": "请先登录"}), 401)
    return uid, None


def get_chat_context(user_id: int, limit: int = 20) -> List[Dict[str, str]]:
    db = get_db()
    rows = db.execute(
        """
        SELECT role, content
        FROM chat_messages
        WHERE user_id = ?
        ORDER BY id DESC
        LIMIT ?
        """,
        (user_id, limit),
    ).fetchall()
    rows = list(reversed(rows))
    return [{"role": r["role"], "content": r["content"]} for r in rows]


def save_message(user_id: int, role: str, content: str) -> None:
    db = get_db()
    db.execute(
        "INSERT INTO chat_messages(user_id, role, content, created_at) VALUES (?, ?, ?, ?)",
        (user_id, role, content, datetime.utcnow().isoformat()),
    )
    db.commit()


def get_chat_context_by_key(user_key: str, limit: int = 20) -> List[Dict[str, str]]:
    db = get_db()
    rows = db.execute(
        """
        SELECT role, content
        FROM chat_history
        WHERE user_key = ?
        ORDER BY id DESC
        LIMIT ?
        """,
        (user_key, limit),
    ).fetchall()
    rows = list(reversed(rows))
    return [{"role": r["role"], "content": r["content"]} for r in rows]


def save_message_by_key(user_key: str, role: str, content: str) -> None:
    db = get_db()
    db.execute(
        "INSERT INTO chat_history(user_key, role, content, created_at) VALUES (?, ?, ?, ?)",
        (user_key, role, content, datetime.utcnow().isoformat()),
    )
    db.commit()


@app.route("/")
def index():
    return send_from_directory(BASE_DIR, "index.html")


@app.get("/assets/<path:filename>")
def serve_assets(filename: str):
    return send_from_directory(os.path.join(BASE_DIR, "assets"), filename)


@app.before_request
def ensure_db():
    init_db()


@app.post("/api/register")
def register():
    payload = request.get_json(silent=True) or {}
    username = (payload.get("username") or "").strip()
    nickname = (payload.get("nickname") or "").strip()
    password = payload.get("password") or ""
    question_id = payload.get("security_question_id")
    answer = (payload.get("security_answer") or "").strip()

    if len(username) < 3:
        return jsonify({"error": "用户名至少 3 位"}), 400
    if len(nickname) < 2:
        return jsonify({"error": "昵称至少 2 位"}), 400
    if len(password) < 8:
        return jsonify({"error": "密码至少 8 位"}), 400
    q_ids = {q["id"] for q in SECURITY_QUESTIONS}
    if question_id not in q_ids:
        return jsonify({"error": "请选择有效密保问题"}), 400
    if len(answer) < 2:
        return jsonify({"error": "密保答案至少 2 位"}), 400

    db = get_db()
    existing = db.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
    if existing:
        return jsonify({"error": "用户名已存在"}), 409

    pwd_hash = generate_password_hash(password)
    ans_hash = generate_password_hash(answer.lower())
    db.execute(
        """
        INSERT INTO users(username, nickname, password_hash, security_question_id, security_answer_hash, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (username, nickname, pwd_hash, question_id, ans_hash, datetime.utcnow().isoformat()),
    )
    db.commit()
    return jsonify({"message": "注册成功"})


@app.post("/api/login")
def login():
    payload = request.get_json(silent=True) or {}
    username = (payload.get("username") or "").strip()
    password = payload.get("password") or ""

    db = get_db()
    user = db.execute(
        "SELECT id, username, nickname, password_hash FROM users WHERE username = ?",
        (username,),
    ).fetchone()
    if not user or not check_password_hash(user["password_hash"], password):
        return jsonify({"error": "用户名或密码错误"}), 401

    session.clear()
    session["user_id"] = int(user["id"])
    session["username"] = user["username"]
    session["nickname"] = user["nickname"] or user["username"]
    return jsonify(
        {
            "message": "登录成功",
            "username": user["username"],
            "nickname": user["nickname"] or user["username"],
        }
    )


@app.post("/api/logout")
def logout():
    session.clear()
    return jsonify({"message": "已退出登录"})


@app.get("/api/me")
def me():
    uid = current_user_id()
    if not uid:
        return jsonify({"logged_in": False}), 401
    return jsonify(
        {
            "logged_in": True,
            "user_id": uid,
            "username": session.get("username", ""),
            "nickname": session.get("nickname", session.get("username", "")),
        }
    )


@app.get("/api/security-questions")
def security_questions():
    return jsonify({"questions": SECURITY_QUESTIONS})


@app.post("/api/password-recovery/verify")
def password_recovery_verify():
    payload = request.get_json(silent=True) or {}
    username = (payload.get("username") or "").strip()
    question_id = payload.get("security_question_id")
    answer = (payload.get("security_answer") or "").strip().lower()

    # 统一错误提示，避免暴露用户名是否存在
    generic_error = jsonify({"error": "密保校验失败，请检查信息后重试"})

    if not username or question_id is None or not answer:
        return generic_error, 400

    db = get_db()
    user = db.execute(
        """
        SELECT id, security_question_id, security_answer_hash
        FROM users
        WHERE username = ?
        """,
        (username,),
    ).fetchone()
    if not user:
        return generic_error, 400
    if user["security_question_id"] != question_id:
        return generic_error, 400
    if not user["security_answer_hash"] or not check_password_hash(user["security_answer_hash"], answer):
        return generic_error, 400

    session["recovery_user_id"] = int(user["id"])
    session["recovery_nonce"] = secrets.token_hex(16)
    return jsonify({"message": "验证通过，可重置密码"})


@app.post("/api/password-recovery/reset")
def password_recovery_reset():
    payload = request.get_json(silent=True) or {}
    new_password = payload.get("new_password") or ""
    recovery_user_id = session.get("recovery_user_id")

    if not recovery_user_id:
        return jsonify({"error": "请先完成密保验证"}), 401
    if len(new_password) < 8:
        return jsonify({"error": "新密码至少 8 位"}), 400

    db = get_db()
    db.execute(
        "UPDATE users SET password_hash = ? WHERE id = ?",
        (generate_password_hash(new_password), recovery_user_id),
    )
    db.commit()
    session.pop("recovery_user_id", None)
    session.pop("recovery_nonce", None)
    return jsonify({"message": "密码重置成功，请返回登录"})


@app.get("/api/diaries")
def get_diaries():
    uid, err = require_login_user_id()
    if err:
        return err
    db = get_db()
    rows = db.execute(
        """
        SELECT diary_date, mood, tags_json, content
        FROM diaries
        WHERE user_id = ?
        ORDER BY diary_date DESC
        """,
        (uid,),
    ).fetchall()
    diaries = []
    for r in rows:
        try:
            tags = json.loads(r["tags_json"] or "[]")
        except json.JSONDecodeError:
            tags = []
        diaries.append(
            {
                "date": r["diary_date"],
                "mood": r["mood"],
                "tags": tags,
                "content": r["content"],
            }
        )
    return jsonify({"items": diaries})


@app.post("/api/diaries")
def save_diary():
    uid, err = require_login_user_id()
    if err:
        return err
    payload = request.get_json(silent=True) or {}
    diary_date = (payload.get("date") or "").strip()
    mood = int(payload.get("mood") or 3)
    tags = payload.get("tags") or []
    content = (payload.get("content") or "").strip()
    if not diary_date or not content:
        return jsonify({"error": "日期和内容不能为空"}), 400
    if not isinstance(tags, list):
        tags = []
    tags = [str(x).strip() for x in tags if str(x).strip()]
    now = datetime.utcnow().isoformat()
    db = get_db()
    db.execute(
        """
        INSERT INTO diaries(user_id, diary_date, mood, tags_json, content, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id, diary_date) DO UPDATE SET
          mood = excluded.mood,
          tags_json = excluded.tags_json,
          content = excluded.content,
          updated_at = excluded.updated_at
        """,
        (uid, diary_date, mood, json.dumps(tags, ensure_ascii=False), content, now, now),
    )
    db.commit()
    return jsonify({"message": "保存成功"})


@app.delete("/api/diaries/<diary_date>")
def delete_diary(diary_date: str):
    uid, err = require_login_user_id()
    if err:
        return err
    db = get_db()
    db.execute(
        "DELETE FROM diaries WHERE user_id = ? AND diary_date = ?",
        (uid, diary_date),
    )
    db.commit()
    return jsonify({"message": "删除成功"})


@app.get("/api/treeholes")
def get_treeholes():
    uid, err = require_login_user_id()
    if err:
        return err
    db = get_db()
    rows = db.execute(
        """
        SELECT t.id, t.user_id, t.mood, t.visibility, t.content, t.hugs, t.created_at, u.username
        FROM treeholes t
        JOIN users u ON u.id = t.user_id
        WHERE t.visibility = 'public' OR t.user_id = ?
        ORDER BY t.hugs DESC, t.created_at DESC
        """,
        (uid,),
    ).fetchall()
    items = []
    for r in rows:
        rep_rows = db.execute(
            """
            SELECT tr.reply_text
            FROM treehole_replies tr
            WHERE tr.post_id = ?
            ORDER BY tr.created_at ASC
            """,
            (r["id"],),
        ).fetchall()
        items.append(
            {
                "id": r["id"],
                "owner_user_id": r["user_id"],
                "owner_account": r["username"],
                "mood": r["mood"],
                "visibility": r["visibility"],
                "content": r["content"],
                "hugs": r["hugs"],
                "time": int(datetime.fromisoformat(r["created_at"]).timestamp() * 1000),
                "replies": [x["reply_text"] for x in rep_rows],
            }
        )
    return jsonify({"items": items})


@app.post("/api/treeholes")
def create_treehole():
    uid, err = require_login_user_id()
    if err:
        return err
    payload = request.get_json(silent=True) or {}
    mood = (payload.get("mood") or "").strip() or "平静"
    visibility = "self_only" if payload.get("visibility") == "self_only" else "public"
    content = (payload.get("content") or "").strip()
    if not content:
        return jsonify({"error": "请输入内容"}), 400
    if re_search_bad(content):
        return jsonify({"error": "内容疑似违规，发布失败"}), 400
    db = get_db()
    db.execute(
        """
        INSERT INTO treeholes(user_id, mood, visibility, content, hugs, created_at)
        VALUES (?, ?, ?, ?, 0, ?)
        """,
        (uid, mood, visibility, content, datetime.utcnow().isoformat()),
    )
    db.commit()
    return jsonify({"message": "发布成功"})


def re_search_bad(content: str) -> bool:
    import re
    return bool(re.search(r"(暴力|色情|广告|辱骂)", content))


@app.post("/api/treeholes/<int:post_id>/hug")
def hug_treehole(post_id: int):
    uid, err = require_login_user_id()
    if err:
        return err
    db = get_db()
    db.execute("UPDATE treeholes SET hugs = hugs + 1 WHERE id = ?", (post_id,))
    db.commit()
    return jsonify({"message": "已抱抱"})


@app.post("/api/treeholes/<int:post_id>/reply")
def reply_treehole(post_id: int):
    uid, err = require_login_user_id()
    if err:
        return err
    payload = request.get_json(silent=True) or {}
    txt = (payload.get("reply_text") or "").strip()
    if not txt:
        return jsonify({"error": "回复内容不能为空"}), 400
    db = get_db()
    db.execute(
        "INSERT INTO treehole_replies(post_id, user_id, reply_text, created_at) VALUES (?, ?, ?, ?)",
        (post_id, uid, txt, datetime.utcnow().isoformat()),
    )
    db.commit()
    return jsonify({"message": "回复成功"})


@app.delete("/api/treeholes/<int:post_id>")
def delete_treehole(post_id: int):
    uid, err = require_login_user_id()
    if err:
        return err
    db = get_db()
    owner = db.execute("SELECT user_id FROM treeholes WHERE id = ?", (post_id,)).fetchone()
    if not owner or owner["user_id"] != uid:
        return jsonify({"error": "无权限删除"}), 403
    db.execute("DELETE FROM treehole_replies WHERE post_id = ?", (post_id,))
    db.execute("DELETE FROM treeholes WHERE id = ?", (post_id,))
    db.commit()
    return jsonify({"message": "删除成功"})


@app.get("/api/health")
def health():
    if not ZHIPU_API_KEY:
        return (
            jsonify(
                {
                    "ok": False,
                    "provider": "zhipu",
                    "message": "未检测到 ZHIPU_API_KEY，请检查 .env 或 key.env",
                }
            ),
            500,
        )

    url = f"{ZHIPU_BASE_URL}/chat/completions"
    headers = {
        "Authorization": f"Bearer {ZHIPU_API_KEY}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": ZHIPU_MODEL,
        "stream": False,
        "temperature": 0.1,
        "max_tokens": 8,
        "messages": [{"role": "user", "content": "ping"}],
    }
    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=20)
        if resp.status_code != 200:
            return (
                jsonify(
                    {
                        "ok": False,
                        "provider": "zhipu",
                        "message": f"智谱接口返回异常状态: {resp.status_code}",
                        "detail": resp.text[:300],
                    }
                ),
                502,
            )
        return jsonify(
            {
                "ok": True,
                "provider": "zhipu",
                "model": ZHIPU_MODEL,
                "message": "智谱 AI 已连接",
            }
        )
    except Exception as exc:
        return (
            jsonify(
                {
                    "ok": False,
                    "provider": "zhipu",
                    "message": "智谱 AI 连通失败",
                    "detail": str(exc),
                }
            ),
            502,
        )


def stream_chat_to_zhipu(messages: List[Dict[str, str]]) -> Generator[str, None, str]:
    if not ZHIPU_API_KEY:
        raise RuntimeError("ZHIPU_API_KEY 未配置")

    url = f"{ZHIPU_BASE_URL}/chat/completions"
    headers = {
        "Authorization": f"Bearer {ZHIPU_API_KEY}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": ZHIPU_MODEL,
        "stream": True,
        "temperature": 0.6,
        "messages": messages,
    }

    assistant_text = []
    with requests.post(url, headers=headers, json=payload, stream=True, timeout=120) as resp:
        if resp.status_code != 200:
            body = resp.text[:500]
            raise RuntimeError(f"模型服务错误: {resp.status_code} {body}")

        for raw_line in resp.iter_lines(decode_unicode=True):
            if not raw_line:
                continue
            line = raw_line.strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                obj = json.loads(data)
            except json.JSONDecodeError:
                continue

            choices = obj.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta") or {}
            token = delta.get("content")
            if token is None:
                msg = choices[0].get("message") or {}
                token = msg.get("content", "")
            if token:
                assistant_text.append(token)
                payload = json.dumps({"delta": token}, ensure_ascii=False)
                yield f"data: {payload}\n\n"

    full_text = "".join(assistant_text)
    return full_text


@app.post("/api/chat")
def chat():
    payload = request.get_json(silent=True) or {}
    user_text = (payload.get("message") or "").strip()
    if not user_text:
        return jsonify({"error": "消息不能为空"}), 400

    system_prompt = (
        "你是 MoodArk 心舟的温柔专业心理陪伴师。"
        "你只提供情绪支持、倾听、共情和可执行的放松建议；"
        "不进行医学诊断、不替代心理咨询与急救服务。"
        "若用户出现自伤他伤风险，请明确建议立刻联系当地紧急服务与专业机构。"
    )
    # 游客与登录用户统一：AI 对话不存储、不记录、不写数据库。
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_text},
    ]

    def generate():
        assistant_full = ""
        try:
            gen = stream_chat_to_zhipu(messages)
            while True:
                try:
                    chunk = next(gen)
                    yield chunk
                except StopIteration as stop:
                    assistant_full = stop.value or ""
                    break
            yield "event: done\ndata: [DONE]\n\n"
        except Exception as exc:
            err = str(exc).replace("\n", " ")
            yield f"event: error\ndata: {err}\n\n"

    return Response(stream_with_context(generate()), mimetype="text/event-stream")


if __name__ == "__main__":
    with app.app_context():
        init_db()
    app.run(host="0.0.0.0", port=5000, debug=True)
