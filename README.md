# MoodArk 心舟

基于 Flask + SQLite + 智谱 GLM 的心理情绪疗愈网站示例。

## 1. 本地运行

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
```

编辑 `.env`，填写：

- `SECRET_KEY`
- `ZHIPU_API_KEY`

启动：

```bash
python app.py
```

访问：`http://127.0.0.1:5000`

## 2. 公网部署建议

生产环境推荐：

- 使用 `gunicorn` 运行 Flask 应用：

```bash
gunicorn -w 2 -b 0.0.0.0:5000 app:app
```

- 反向代理（Nginx/Caddy）开启 HTTPS
- 将 `COOKIE_SECURE=1`
- 保持 `.env` 不入库，密钥只在服务器环境变量中配置

## 3. 安全说明

- API Key 仅存在后端 `.env` / 环境变量
- 前端不直接请求智谱域名
- 密码使用哈希存储（Werkzeug `generate_password_hash`）
- `/api/chat` 要求已登录会话
