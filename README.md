# XiaoTV 📺

一句话让小爱同学帮你把视频投屏到电视：

> **「小爱同学，帮我在B站上搜索猫和老鼠」** —— B站搜索直接投屏，自动连播整个播放列表
>
> **「小爱同学，我想看猫和老鼠」** —— 不带「电影/电视剧」的观看需求，自动走 B站
>
> **「小爱同学，我想看电影西虹市首富」** —— 经 MoonTV 聚合搜索投屏
>
> **「小爱同学，放电视剧漫长的季节第五集」** —— 指定集数播放，支持中文数字
>
> **「小爱同学，下一集 / 继续播放」** —— 语音换集 / 断点续播

适合运行在 NAS（飞牛OS / 群晖 / 威联通等）或任何 7×24 开机的 Linux 主机上。

## 原理

```
小爱音箱 ──(小米云端对话记录轮询)──▶ XiaoTV (Docker)
                                       │
            ┌─ B站 WBI 搜索 → 免登录解析 mp4 直链 ──┤
            │                                      ├─▶ 内置媒体代理
            └─ MoonTV /api/search → m3u8 聚合源 ────┘   (补Referer/改写m3u8/Range)
                                       │
                                       ▼
                          DLNA 投屏到局域网电视
                     (SSDP 发现 + SetAVTransportURI)
```

- **语音接管**：轮询小米云端对话记录（`miservice-fork`），无需破解音箱、无需 root；兼容新旧固件（新固件自动走 App「对话记录」同款接口；TTS 回复自动适配 MIoT 通道）
- **电视离线节能**：每轮先本地探测投屏电视是否在线，电视没开机就跳过小米接口查询（可在高级设置关闭/调整重探测间隔）；电视开机后自动恢复监听，离线期间积压的指令不会补执行
- **B站**：WBI 签名搜索 + `platform=html5` 免登录解析 mp4 直链
- **MoonTV/LunaTV**：调用其 `/api/search`（支持带密码登录），多源并发测速选最快
- **投屏**：SSDP 发现 DLNA 渲染器，`SetAVTransportURI` + `Play`；内置 HTTP 代理解决防盗链与 m3u8 分片改写

## 部署

### 方式一：使用公开镜像（推荐）

```yaml
# docker-compose.yml
services:
  xiaotv:
    image: ghcr.io/qiranchenk/xiaotv:latest
    container_name: xiaotv
    network_mode: host          # DLNA/SSDP 组播发现必须 host 网络
    volumes:
      - ./data:/data
    environment:
      - PORT=23744              # Web 控制台端口（host 网络下生效）
    restart: unless-stopped
```

```bash
docker compose up -d
```

### 方式二：自行构建

```bash
git clone https://github.com/QiRanChenk/xiaotv.git
cd xiaotv
docker compose up -d --build
```

### 飞牛OS（fnOS）图形化部署

Docker → Compose → 新建项目 → 粘贴上面的 compose 内容 → 启动即可。

## 配置

浏览器打开 `http://<NAS-IP>:23744`：

1. **小爱音箱**：填小米账号密码 → 「登录并获取音箱列表」→ 选择要监听的音箱
   - 首次登录若触发小米风控，页面会给出验证链接，在浏览器完成验证后重试即可
   - token 缓存在 `data/mi_token.json`，正常运行不会重复登录
2. **MoonTV**：填访问地址与密码（数据库模式再填用户名）→ 测试连接
3. **电视**：点「扫描局域网电视」，默认留空 = 自动投局域网第一台
4. 保存配置，状态变为「运行中 · 语音监听中」即可

## 支持的语音指令

| 指令 | 动作 |
|---|---|
| 在B站上搜索 XXX / B站搜 XXX / 在B站看 XXX / 在B站上看 XXX | B站搜索投屏，自动展开播放列表（合集/分P/搜索列表），**播完自动连播** |
| 我想看 XXX / 我要看 XXX（不带电影/电视剧关键词） | 兜底走 B站搜索投屏 |
| 搜索电视剧 XXX / 我想看电视剧 XXX | MoonTV 搜索，自动选延迟最低的源投屏第 1 集 |
| 搜索电影 XXX / 我想看电影 XXX | 同上 |
| 放电视剧 XXX 第 N 集（支持中文数字：第五集/第十二集） | 搜索并直接投屏指定集 |
| 第 N 集 / 放第 N 集（如「第十二集」「放第三集」） | 当前内容跳转到指定集（电视剧和B站播放列表都支持） |
| 下一集 / 上一集（或 下集 / 上集） | 当前剧集换集（电视剧和B站播放列表都支持） |
| 继续播放 / 接着看 | 断点续播上次的内容（尽量 Seek 回上次进度） |
| 更改播放源 / 换个源 / 下一个源 / 切换线路 / 换条线路 | 循环切换 MoonTV 播放源（自动跳过投屏失败的，换源不换集） |
| 停止投屏 / 关闭投屏 / 退出投屏 | 停止电视播放（进度自动记忆） |

其他细节：

- 「我想看 XXX」不带「电影/电视剧」关键词时**兜底走 B站搜索**（小爱自带资源以音频为主，看视频走 B站更符合直觉）
- 识别到小爱说「抱歉，暂不支持该功能」等兜底回答时，会**自动掐断**音箱播报，再执行指令
- 语音识别常见同音错字内置纠正（如「西红柿首富」→「西虹市首富」），可自行扩充 `ASR_CORRECTIONS`
- 指令经云端对话记录识别，延迟约 3~8 秒属正常

## 注意事项

- **网络**：DLNA/SSDP 基于组播，容器必须 `network_mode: host`；电视与 NAS 需在同一网段
- **m3u8 兼容性**：MoonTV 资源多为 HLS。大部分智能电视的 DLNA 播放器支持 HLS；个别电视不支持时可看日志确认投放状态
- **B站直链**：免登录清晰度以接口返回为准；会员专享/地区限制内容无法解析
- **小米风控**：频繁换 IP/设备登录可能触发验证；按页面提示完成一次验证即可
- 本工具仅限家庭内网使用，请勿暴露到公网

## 项目结构

```
app/
├── main.py       # FastAPI：Web 控制台 + API + 生命周期
├── core.py       # 核心编排：轮询→解析→搜索→投屏→进度跟踪
├── xiaomi.py     # 小米登录(风控处理)/对话记录/TTS/MIoT（miservice-fork）
├── commands.py   # 语音指令解析（含中文数字集数）
├── bilibili.py   # B站 WBI 搜索 + 直链解析
├── moontv.py     # MoonTV/LunaTV 登录 + 搜索 + 多源测速
├── dlna.py       # SSDP 发现 + AVTransport 投屏/Seek/进度
├── proxy.py      # 媒体代理（补 Referer、改写 m3u8、Range）
└── static/       # Web 控制台
```

## 致谢

- [xiaomusic](https://github.com/hanxi/xiaomusic) —— 本项目灵感来源，「轮询小爱对话记录接管语音指令」的开创者
- [miservice / MiService](https://github.com/Yonsm/MiService)（[yihong0618](https://github.com/yihong0618/MiService) / [miservice-fork](https://pypi.org/project/miservice-fork/)）—— 小米云服务接口库
- [MoonTV / LunaTV](https://github.com/MoonTechLab/LunaTV) —— 聚合影视搜索
- [async-upnp-client](https://github.com/StevenLooman/async_upnp_client) —— DLNA/UPnP 协议栈
- [FastAPI](https://github.com/fastapi/fastapi) / [aiohttp](https://github.com/aio-libs/aiohttp)
- DeepSeek Harness —— AI 编程助手，本项目的大部分开发与真机调试由它驱动完成

## License

[MIT](LICENSE) © XiaoTV Contributors

> 本项目仅供个人学习交流使用，与小米/哔哩哔哩/MoonTV 无任何官方关联。
> 请遵守相关平台的服务条款，勿用于商业用途。
