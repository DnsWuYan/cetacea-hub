# Cetacea Hub · 哦鲸鲸中转站

[![CI](https://github.com/DnsWuYan/cetacea-hub/actions/workflows/ci.yml/badge.svg)](https://github.com/DnsWuYan/cetacea-hub/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-00f3ff.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.10%2B-ff007f.svg)](https://www.python.org/)

本人因UU远程要收费，买了个域名搞monnlight串流。又感觉只用来串流太浪费了，就跟大肥鱼搞出了自己的第一个项目，本项目为本人自用，主要通过网站在局域网内互传文件与笔记，公网互传还在琢磨（可能以后会把家里的台式当服务器使，感觉就是低配的NAS），望各位大佬提出不足与改进意见oz。

一个单文件 Flask 网页文件站：**把文件存在本机或 Cloudflare R2**，登录后从浏览器上传/下载/分享，附赠一个能存颜文字的赛博笔记本。

全部资源本地打包，不依赖外部 CDN。

![首页](https://cdn.jsdelivr.net/gh/DnsWuYan/cetacea-hub@main/docs/img/hub.png)

![笔记本](https://cdn.jsdelivr.net/gh/DnsWuYan/cetacea-hub@main/docs/img/notes.png)

## 功能
> **在线演示**：<https://hub.9181202.xyz>（因本人没有服务器，是在笔电上跑的，大部分的时候网站会不在线，想看效果还是本地跑好些）

**文件**
- 两种存放位置，上传前自己选：`☁️ R2 云盘` / `🏠 这台电脑`
- 拖拽上传、进度条、多片并发、**断点续传**（同一文件重传会自动跳过已传分片）
- **随时终止并清理**：中断后服务端会把半截分片和残存文件删干净
- R2 文件走浏览器直传（预签名 URL），不占服务器带宽；本机文件走服务端分片
- 下载：R2 文件 302 到自定义域名（边缘直发）；本机文件走服务端，支持 Range
- 分享：本机文件给 24 小时临时链接，R2 文件给永久公网链接
- R2 对象名带 8 位随机前缀（列表里仍显示原名），公开域名下别人猜不到直链
- 文件列表显示大小、来源、时间，支持删除

**笔记本**
- 新建 / 命名 / 保存，标题留空自动叫「无题」
- 一排颜文字按钮，点一下插到光标处
- 每篇笔记可以单独选存本机还是 R2，换位置会整体搬迁
- 本机存盘用「临时文件 + 原子替换」，写一半断电不会坏档

**其他**
- 单口令登录、失败次数锁定（5 次 / 5 分钟）
- 访问量很小的看板娘喂食小游戏（记录存在本机）
- 全部配置走环境变量，仓库里没有任何密钥

## 快速开始

需要 Python 3.10+。

```bash
git clone https://github.com/DnsWuYan/cetacea-hub.git
cd cetacea-hub
python -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env           # 改一下 ADMIN_PASSWORD
python hub_app.py
```

打开 <http://127.0.0.1:5001>，用 `.env` 里的口令登录。

不配 R2 也能跑：文件只会存在本机 `uploads/`，页面上 R2 相关的入口会提示不可用。

### 用 Docker 跑

```bash
cp .env.example .env           # 至少填 ADMIN_PASSWORD
docker compose up -d
```

数据落在同目录的 `uploads/`、`notes/`，删容器不丢文件。健康检查走 `GET /healthz`。

### 跑测试

```bash
pip install pytest
pytest -q
```

CI 会在 Python 3.10 / 3.12 上跑同一套（登录、上传下载、笔记、无 R2 降级）。

## 配置

所有配置都在 `.env`（也支持直接设环境变量，环境变量优先）：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `ADMIN_PASSWORD` | 随机生成并打印 | 登录口令，**一定要改** |
| `PORT` | `5001` | 监听端口 |
| `MAX_UPLOAD_MB` | `64` | 单个请求体上限；走隧道建议 64 |
| `DL_CHUNK_MB` | `32` | 服务端每段下载上限 |
| `PUBLIC_URL` | 空 | 填了之后分享链接用这个域名，不填用请求 Host |
| `COOKIE_SECURE` | `0` | 跑在 https 后面时设 `1` |
| `R2_ACCESS_KEY` / `R2_SECRET_KEY` | 空 | R2 API Token 的 AK/SK |
| `R2_ENDPOINT` | 空 | `https://<accountid>.r2.cloudflarestorage.com` |
| `R2_BUCKET` | 空 | 桶名 |
| `R2_PUBLIC_BASE` | 空 | 桶绑的自定义域名，填了下载会 302 过去直发 |
| `R2_MAX_SIZE` | 9GB | 用量提示阈值 |

四个 `R2_*` 只要缺一个，程序就自动进入「仅本机」模式。

## 接 R2（可选）

1. Cloudflare 控制台 → R2 → 创建桶
2. **Manage R2 API Tokens** → 创建令牌，权限选「对象读 & 写」
3. 把 AK / SK / endpoint / 桶名填进 `.env`
4. **配置 CORS**（浏览器直传必须），桶 → Settings → CORS Policy：

```json
[
  {
    "AllowedOrigins": ["https://你的站点域名"],
    "AllowedMethods": ["PUT", "GET", "HEAD"],
    "AllowedHeaders": ["*"],
    "ExposeHeaders": ["ETag"],
    "MaxAgeSeconds": 3600
  }
]
```

5. 想要更快的下载，给桶绑一个自定义域名（Settings → Custom Domains），
   然后把 `R2_PUBLIC_BASE` 填成 `https://你的子域名`。

> 自定义域名是「公共读」的：拿到 URL 的人不需要登录也能下载。私人文件建议起名时注意一下，或者干脆只放本机。

## 挂到公网

最省事的是 Cloudflare Tunnel（不用开端口、不用公网 IP）：

```bash
cloudflared tunnel login
cloudflared tunnel create my-hub
cloudflared tunnel route dns my-hub hub.example.com
cloudflared tunnel run my-hub
```

`~/.cloudflared/config.yml`：

```yaml
tunnel: <tunnel-id>
credentials-file: C:\Users\<you>\.cloudflared\<tunnel-id>.json
ingress:
  - hostname: hub.example.com
    service: http://localhost:5001
  - service: http_status:404
```

> **踩过的坑**：Cloudflare 隧道对**上行请求体**（上传）限速很狠，实测只有 40–90KB/s 且抖动 3 倍，
> 加并发也没用；下行正常。所以大文件建议：要么存 R2（浏览器直传），要么直接把文件拷进 `uploads/` 目录。
> 隧道改用 `protocol: http2` 比默认的 QUIC 快 3 倍左右（写进 `config.yml`）。

## 目录结构

```
hub_app.py            全部后端（路由、R2、分片、笔记）
templates/hub.html    主页面（单文件，内联 CSS/JS）
templates/login.html  登录页
static/whale_girl.png 看板娘
tests/                冒烟测试（pytest，不联网）
uploads/              本机文件（运行时生成，不提交）
notes/                本机笔记（运行时生成，不提交）
.parts/               上传分片的临时目录
```

## 已知限制

- 单用户单口令，没有多用户 / 权限体系
- 笔记是纯文本，不支持 Markdown 渲染
- 浏览器直传 R2 受 CORS 限制，桶没配好会一直失败
- 大文件下载目前是「浏览器原生单连接」；并行分片下载在手机上会因为内存问题翻车，所以默认没开

## 路线图（欢迎认领）

- [ ] 多用户 / 只读分享账号
- [ ] 笔记 Markdown 预览、搜索
- [ ] 文件预览（图片、视频在线播放）
- [ ] 并行分片下载 + File System Access API
- [ ] Docker / docker-compose
- [ ] 更完整的自动化测试

## 参与

欢迎提 Issue 和 PR，尤其想要：**UI 改进建议**、**在别的平台（Linux/macOS）上的兼容问题**、**R2/其他 S3 兼容存储的适配**。

提交前请看一下 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 许可

代码是 [MIT](LICENSE)。


想要修改大肥鱼形象的话，把 `templates/hub.html` 和 `templates/login.html` 里的 `.whale` 换掉就行。
