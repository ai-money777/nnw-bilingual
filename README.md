# NetNewsWire 中英对照 / Bilingual Reading for NetNewsWire

给 [NetNewsWire](https://netnewswire.com) 加一个**段落级中英对照**：每段英文下面自动跟一段中文译文。中文文章自动跳过。

Bilingual, paragraph-level translation inside NetNewsWire’s reading view — English paragraph followed by its Chinese translation. Chinese articles are skipped automatically.

![效果](screenshot.png)

## 特点

- **不换阅读器、不重新订阅**：用自定义主题实现，保留你现有的订阅、已读状态、同步账号。
- **段落级对照**：不是整篇塞一段译文，而是逐段跟随原文。
- **任意 OpenAI 兼容接口**：OpenCode Go 订阅、DeepSeek、OpenAI、硅基流动、Ollama 本地模型都可以。
- **本地优先**：翻译服务跑在自己电脑上，只监听 `127.0.0.1`；原文只发给你选的 API。
- **有缓存**：同一段文字只翻一次，重看旧文章不重复花钱。
- **自动跳过中文**：少数派、36氪这类源不会触发翻译。

## 安装

需要 macOS 13+（NetNewsWire 自身要求 macOS 15+）和 NetNewsWire。

```bash
git clone https://github.com/ai-money777/nnw-bilingual.git
cd nnw-bilingual
./install.sh
```

安装脚本会问你选哪个翻译服务、填自己的 API Key，然后自动完成：

1. 生成一张本地 HTTPS 证书并加入系统信任（**会弹一次 macOS 授权框，点「允许」或输开机密码**）
2. 把主题装进 NetNewsWire 并设为当前主题
3. 把翻译服务注册为开机自启

装完**退出并重新打开 NetNewsWire**，打开任意英文文章即可。

> 为什么需要证书：NetNewsWire 的文章页面 origin 是原文网址（https），从 https 页面请求 `http://127.0.0.1` 会被 WebKit 当作混合内容拦截。所以本地服务必须走 HTTPS，并且证书要被系统信任。服务只监听本机回环地址，局域网访问不到。

## 使用

- 打开英文文章，等 1～10 秒，中文出现在每段下面。
- 右上角「中」按钮：显示 / 隐藏所有译文。
- 右下角状态条：`翻译中 3/20` → `已翻译 20 段`。

## 配置

配置文件在 `~/.nnw-translate/config.json`：

```json
{
  "base_url": "https://api.deepseek.com",
  "api_key": "sk-...",
  "model": "deepseek-chat",
  "batch_size": 16,
  "max_text_chars": 4000,
  "temperature": 0.2
}
```

常用服务：

| 服务 | base_url | model 示例 |
|---|---|---|
| OpenCode Go 订阅 | `https://opencode.ai/inference/go/openai/v1` | `deepseek-v4.1-flash`（或 `glm-5.3-flash`） |
| DeepSeek | `https://api.deepseek.com` | `deepseek-chat` |
| OpenAI | `https://api.openai.com/v1` | `gpt-4o-mini` |
| 硅基流动 | `https://api.siliconflow.cn/v1` | `Qwen/Qwen2.5-7B-Instruct` |
| Ollama 本地 | `http://localhost:11434/v1` | `qwen2.5:7b`（不需要 key） |

OpenCode Go 订阅：`./install.sh` 里选 `1) OpenCode Go 订阅`。`api_key` 留空时，会依次读取环境变量 `OPENCODE_GO_API_KEY`、`OPENCODE_API_KEY`，或本机 OpenCode 的登录态 `~/.local/share/opencode/auth.json`（`opencode-go` 条目），不用重复填 key。OpenCode Go 的 API key 在 [OpenCode Console](https://opencode.ai/console) 生成；如果旧 key 失效（返回 `api_key_expired`），重新生成后填入配置或 `OPENCODE_GO_API_KEY` 即可。模型可用 `curl https://opencode.ai/inference/go/v1/models` 查询。

改完执行：

```bash
nnw-translate restart
```

管理命令：

```bash
nnw-translate status    # 看状态
nnw-translate restart   # 重启（改配置后）
nnw-translate stop      # 停用
nnw-translate log       # 看日志
```

## 卸载

```bash
./uninstall.sh           # 删服务、主题、证书信任，保留配置
./uninstall.sh --purge   # 连配置和缓存一起删
```

## 工作原理

```
NetNewsWire 文章页
   └─ 自定义主题里的 JS
        ├─ 扫描正文段落，判断是否英文
        ├─ POST https://127.0.0.1:8765/translate
        └─ 把返回的中文插到每段后面
                    │
                    ▼
        本机翻译服务（Python，标准库，无依赖）
             ├─ SQLite 缓存
             ├─ 调用 OpenAI 兼容 /chat/completions（含 OpenCode Go 订阅接口）
             └─ OpenCode Go 自动附带 User-Agent 与 x-opencode-session
```

主题文件在 `theme/NNW Bilingual.nnwtheme/`，安装后显示为「中英对照」。

## 常见问题

**文章里出现红色「翻译服务未启动」**
执行 `nnw-translate restart`；还不行看 `~/.nnw-translate/logs/server.log`。

**没有中文**
- 纯中文文章（正常）
- NetNewsWire 缓存了旧页面：切到别的文章再切回来
- 看 `nnw-translate status` 是否 `configured: true`

**中文块位置有偏差**
少数文章把整篇塞在一个 `<p>` 里用 `<br><br>` 分段，主题会先拆段再翻；结构特别怪的文章可能仍有偏差。

**证书过期**
证书有效期 825 天。删掉 `~/.nnw-translate/certs/` 再跑一次 `./install.sh` 即可重新生成。

## 开发与测试

```bash
./tests/run.sh
```

服务回归测试使用临时缓存和 mock 上游；模板测试在无头浏览器里执行真实 `template.html`，覆盖摘要嵌套 HTML、普通正文、慢响应、坏 JSON、空译文和部分失败。

## 许可

MIT
