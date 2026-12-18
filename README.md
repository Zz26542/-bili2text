# 视频转文字（B 站链接 → 可复制文字）

iPhone 上粘贴 B 站视频链接，提取可复制、可下载的文字。个人学习自用，**0 元**方案。

## 它是怎么工作的

两条路，自动选：

1. **有字幕** → 直接读官方/AI 字幕。最快、最准、不花转写额度。
2. **没字幕** → 取视频里的音轨 → 切成 10 分钟一段 → 送免费语音识别服务转成文字。

最后输出三种格式：纯文字、带时间戳、SRT 字幕文件，都能一键复制或下载。

网页是「PWA」：在 iPhone Safari 里打开后，点分享 →「添加到主屏幕」，桌面就多个图标，点开跟 APP 一样。所以不用做 APP。

## 目录结构

```
bili2text/
├── backend/         服务端（负责解析链接、转写）
│   ├── app.py       Web 服务入口
│   ├── bili.py      B 站链接解析、字幕、音轨
│   ├── asr.py       语音转文字（双通道 + 降级）
│   ├── requirements.txt
│   └── .env.example 配置模板
└── frontend/        网页（你手机上看到的界面）
    ├── index.html
    ├── manifest.webmanifest
    └── sw.js
```

## 一、本机先跑起来（验证用）

需要 Python 3.10+。

```bash
cd backend
python -m venv .venv
# Windows
.venv\Scripts\activate
# Mac/Linux
source .venv/bin/activate

pip install -r requirements.txt
```

装 ffmpeg（切片用，音轨路径需要）：

- Windows：`winget install Gyan.FFmpeg` 或从 ffmpeg.org 下载解压后加入 PATH
- Mac：`brew install ffmpeg`
- Linux：`sudo apt install ffmpeg`

配置密钥（可选，但要真正转写必须填一个）：

```bash
cp .env.example .env
# 编辑 .env，至少填 SILICONFLOW_API_KEY 或 GROQ_API_KEY 其中一个
```

启动：

```bash
uvicorn app:app --host 0.0.0.0 --port 8000
```

浏览器打开 `http://localhost:8000`。手机和电脑在同一 WiFi 时，用 `http://电脑IP:8000` 也能开。

## 二、免费密钥怎么拿

| 服务 | 用途 | 注册地址 | 免费额度 |
|---|---|---|---|
| SiliconFlow | 首选转写（中文准） | cloud.siliconflow.cn | SenseVoiceSmall 模型免费 |
| Groq | 备选转写 | console.groq.com | 每天 8 小时音频，2000 次请求 |

拿到 key 填进 `.env` 对应行即可。两个都填时，首选失败会自动切备选。

**想读官方字幕**：需要你自己的 B 站登录态。浏览器登录 bilibili.com → F12 → Application → Cookies → 复制 `SESSDATA` 的值，填到 `.env` 的 `SESSDATA=`。不填也能用，只是每次都走语音转写。

**访问口令**：把 `.env` 里的 `ACCESS_TOKEN` 改成你自己的一串字符。网页第一次会弹窗让你填。

## 三、部署到公网（iPhone 随时随地能用）

免费组合：前端放 Cloudflare Pages，后端放 Oracle 永久免费主机。

### 前端 → Cloudflare Pages

1. 把 `frontend` 文件夹传到 GitHub 仓库。
2. Cloudflare Dashboard → Workers & Pages → Create → Pages → 连 GitHub → 选仓库。
3. 构建命令留空，输出目录填 `frontend`（如果仓库根目录就是 frontend 内容则填 `/`）。
4. 得到网址如 `xxx.pages.dev`，手机打开它。

### 后端 → Oracle Cloud 永久免费 ARM 主机

1. 注册 Oracle Cloud Free Tier（要绑卡验证，不扣费），创建 ARM 实例（Ubuntu）。
2. SSH 登录后装环境：

```bash
sudo apt update
sudo apt install -y python3-venv ffmpeg git
git clone <你的仓库> bili2text
cd bili2text/backend
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
nano .env          # 填密钥和口令
```

3. 用 systemd 常驻运行（建 `/etc/systemd/system/b2t.service`）：

```ini
[Unit]
Description=Bili2Text
After=network.target

[Service]
WorkingDirectory=/home/ubuntu/bili2text/backend
ExecStart=/home/ubuntu/bili2text/backend/.venv/bin/uvicorn app:app --host 0.0.0.0 --port 8000
Restart=always
User=ubuntu

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now b2t
```

4. 安全组放行 8000 端口，或前面挂 Nginx + 免费证书更稳妥。
5. 前端 `index.html` 里的 `/api/...` 请求改成 `https://你的服务器IP:8000/api/...`（跨域已允许）。

### 保活提醒

Oracle 免费机连续 7 天 CPU/网络利用率低于 20% 可能被回收。加个定时任务每周访问一次即可。

## 四、合规边界（重要）

- 仅个人学习自用，**不要公开部署给陌生人用**，不要传播转写结果。
- B 站用户协议禁止未经许可用自动程序获取数据。本项目已经做了两件事降低风险：**优先读官方字幕**、**提供「上传自己的音频」路径**（完全不碰 B 站接口）。
- 不处理付费/大会员/番剧内容；遇到这类会明确报错。
- `SESSDATA` 是你自己的账号凭据，只存在你自己的服务器环境变量里，不写日志、不上传、不共享。

## 五、常见问题

**取不到音轨 / 提示付费内容**：这类视频本方案不处理，用「上传自己的音频」路径。

**转写结果有错别字**：语音识别对专名、数字会出错，结果页可以直接编辑再复制。有字幕的视频优先走字幕，准确性更好。

**长视频很慢**：会切成 10 分钟一段顺序转写，页面有进度条。

**iPhone 添加到主屏幕后 API 连不上**：检查前端请求地址是否是 https，以及后端跨域是否放行。
