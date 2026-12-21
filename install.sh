#!/bin/bash
#
# NetNewsWire 中英对照 —— 安装脚本
#
# 用法：
#   git clone <repo> nnw-bilingual && cd nnw-bilingual
#   ./install.sh
#
# 非交互（CI / 已有配置）：
#   NNW_TRANSLATE_API_KEY=sk-xxx ./install.sh --yes
#
set -euo pipefail

APP_NAME="NetNewsWire 中英对照"
DATA_DIR="$HOME/.nnw-translate"
APP_DIR="$DATA_DIR/app"
CERT_DIR="$DATA_DIR/certs"
LOG_DIR="$DATA_DIR/logs"
CONFIG="$DATA_DIR/config.json"
PLIST="$HOME/Library/LaunchAgents/com.nnwtranslate.server.plist"
LABEL="com.nnwtranslate.server"
PORT=8765
THEME_NAME="中英对照"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ASSUME_YES=0
[ "${1:-}" = "--yes" ] && ASSUME_YES=1

info()  { printf "\033[1;34m▸\033[0m %s\n" "$*"; }
ok()    { printf "\033[1;32m✓\033[0m %s\n" "$*"; }
warn()  { printf "\033[1;33m!\033[0m %s\n" "$*"; }
fail()  { printf "\033[1;31m✗\033[0m %s\n" "$*"; exit 1; }

# ---------------------------------------------------------------- 环境检查

[ "$(uname -s)" = "Darwin" ] || fail "这个服务只支持 macOS（NetNewsWire 只有 Mac/iOS 版）。"
info "检查环境…"

PYTHON=""
for p in /usr/bin/python3 /usr/local/bin/python3 /opt/homebrew/bin/python3; do
	if [ -x "$p" ]; then PYTHON="$p"; break; fi
done
[ -n "$PYTHON" ] || fail "没找到 python3。请先运行：xcode-select --install"
ok "python3: $PYTHON"

NNW_APP=""
for app in "/Applications/NetNewsWire.app" "$HOME/Applications/NetNewsWire.app"; do
	[ -d "$app" ] && { NNW_APP="$app"; break; }
done
if [ -z "$NNW_APP" ]; then
	NNW_APP="$(mdfind "kMDItemCFBundleIdentifier == 'com.ranchero.NetNewsWire-Evergreen' || kMDItemCFBundleIdentifier == 'com.ranchero.NetNewsWire'" 2>/dev/null | head -1 || true)"
fi
[ -n "$NNW_APP" ] && [ -d "$NNW_APP" ] || fail "没找到 NetNewsWire.app，请先安装 NetNewsWire。"
BUNDLE_ID="$(/usr/libexec/PlistBuddy -c "Print :CFBundleIdentifier" "$NNW_APP/Contents/Info.plist" 2>/dev/null || true)"
[ -n "$BUNDLE_ID" ] || fail "无法读取 NetNewsWire 的 Bundle ID。"
ok "NetNewsWire: $NNW_APP ($BUNDLE_ID)"

# 重复安装时先把旧服务停掉，避免端口被占
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootout "gui/$(id -u)/com.hunnry.nnwtranslate" 2>/dev/null || true
sleep 1
if lsof -nP -iTCP:$PORT -sTCP:LISTEN >/dev/null 2>&1; then
	warn "端口 $PORT 被其他程序占用了："
	lsof -nP -iTCP:$PORT -sTCP:LISTEN | tail -n +2
	exit 1
fi

# ---------------------------------------------------------------- 目录与证书

info "准备目录…"
mkdir -p "$DATA_DIR" "$APP_DIR" "$CERT_DIR" "$LOG_DIR"
chmod 700 "$DATA_DIR" "$CERT_DIR"

if [ ! -f "$CERT_DIR/server.pem" ] || [ ! -f "$CERT_DIR/server.key" ] || [ ! -f "$CERT_DIR/ca.pem" ]; then
	info "生成本地 HTTPS 证书…（第一次安装需要）"
	cd "$CERT_DIR"
	openssl genrsa -out ca.key 2048 2>/dev/null
	openssl req -new -x509 -key ca.key -sha256 -days 3650 \
		-subj "/CN=NNW Local Translate CA/O=Local" -out ca.pem 2>/dev/null
	openssl genrsa -out server.key 2048 2>/dev/null
	openssl req -new -key server.key -subj "/CN=127.0.0.1" -out server.csr 2>/dev/null
	printf 'subjectAltName=IP:127.0.0.1,DNS:localhost\nbasicConstraints=CA:FALSE\nkeyUsage=digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n' > san.cnf
	openssl x509 -req -in server.csr -CA ca.pem -CAkey ca.key -CAcreateserial \
		-days 825 -sha256 -extfile san.cnf -out server.pem 2>/dev/null
	chmod 600 ca.key server.key
	cd "$REPO_DIR"
	ok "证书已生成（有效期 825 天）"
else
	ok "证书已存在，跳过"
fi

if security verify-cert -c "$CERT_DIR/server.pem" >/dev/null 2>&1; then
	ok "证书已被系统信任"
else
	info "把本地 CA 加入钥匙串（macOS 会弹一次授权框，请点「允许」或输入开机密码）…"
	if security add-trusted-cert -r trustRoot -k "$HOME/Library/Keychains/login.keychain-db" "$CERT_DIR/ca.pem" 2>/dev/null; then
		if security verify-cert -c "$CERT_DIR/server.pem" >/dev/null 2>&1; then
			ok "证书信任成功"
		else
			warn "证书已导入但校验未通过，文章可能仍然无法翻译。"
		fi
	else
		warn "自动导入失败。请手动信任："
		warn "  打开「钥匙串访问」→ 登录 → 拖入 $CERT_DIR/ca.pem → 双击 → 信任 → 始终信任"
	fi
fi

# ---------------------------------------------------------------- 配置

info "配置翻译接口…"
if [ -f "$CONFIG" ]; then
	ok "已有配置：$CONFIG"
fi

CUR_BASE="$(python3 -c "import json;print(json.load(open('$CONFIG')).get('base_url',''))" 2>/dev/null || echo "")"
CUR_MODEL="$(python3 -c "import json;print(json.load(open('$CONFIG')).get('model',''))" 2>/dev/null || echo "")"
CUR_KEY="$(python3 -c "import json;print(json.load(open('$CONFIG')).get('api_key',''))" 2>/dev/null || echo "")"

BASE_URL="${NNW_TRANSLATE_BASE_URL:-$CUR_BASE}"
MODEL="${NNW_TRANSLATE_MODEL:-$CUR_MODEL}"
API_KEY="${NNW_TRANSLATE_API_KEY:-$CUR_KEY}"

OPENCODE_GO_BASE="https://opencode.ai/inference/go/openai/v1"

opencode_saved_key() {
	if [ -n "${OPENCODE_GO_API_KEY:-}" ]; then echo "$OPENCODE_GO_API_KEY"; return; fi
	if [ -n "${OPENCODE_API_KEY:-}" ]; then echo "$OPENCODE_API_KEY"; return; fi
	python3 - <<'PY'
import json, os, sqlite3
key = ""
db = os.path.expanduser("~/.local/share/opencode/opencode.db")
if os.path.exists(db):
    try:
        con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
        try:
            rows = con.execute(
                "SELECT value FROM credential WHERE active = 1 "
                "AND integration_id IN ('opencode', 'opencode-go') "
                "ORDER BY time_updated DESC"
            ).fetchall()
        finally:
            con.close()
        for (raw,) in rows:
            try:
                val = json.loads(raw)
            except ValueError:
                continue
            if isinstance(val, dict):
                key = val.get("key") or val.get("access") or val.get("token") or ""
                if key:
                    break
    except sqlite3.Error:
        pass
if not key:
    try:
        d = json.load(open(os.path.expanduser("~/.local/share/opencode/auth.json")))
        entry = d.get("opencode-go") or {}
        key = entry.get("key") or entry.get("access") or ""
    except Exception:
        pass
print(key)
PY
}
if [ -n "$BASE_URL" ] && [[ "$BASE_URL" == *"opencode.ai/inference/go"* ]] && [ -z "$API_KEY" ]; then
	API_KEY="$(opencode_saved_key)"
fi

if [ "$ASSUME_YES" -eq 0 ] && [ -t 0 ]; then
	echo ""
	echo "选择翻译服务："
	echo "  1) OpenCode Go 订阅    （用 OpenCode Go 额度）"
	echo "  2) DeepSeek            （便宜）"
	echo "  3) OpenAI"
	echo "  4) 硅基流动 SiliconFlow"
	echo "  5) Ollama 本地模型      （不需要 key）"
	echo "  6) 自定义 OpenAI 兼容接口"
	echo ""
	if [ -n "$BASE_URL" ]; then
		printf "直接回车保留现有设置（%s / %s）：" "$BASE_URL" "$MODEL"
	else
		printf "请选择 [1-6]："
	fi
	read -r CHOICE
	CHOICE="${CHOICE:-0}"

	case "$CHOICE" in
		1)
			BASE_URL="$OPENCODE_GO_BASE"; MODEL="deepseek-v4.1-flash"
			[ -n "$API_KEY" ] || API_KEY="$(opencode_saved_key)"
			;;
		2) BASE_URL="https://api.deepseek.com"; MODEL="deepseek-chat" ;;
		3) BASE_URL="https://api.openai.com/v1"; MODEL="gpt-4o-mini" ;;
		4) BASE_URL="https://api.siliconflow.cn/v1"; MODEL="Qwen/Qwen2.5-7B-Instruct" ;;
		5) BASE_URL="http://localhost:11434/v1"; MODEL="qwen2.5:7b" ;;
		6)
			printf "接口地址（例如 https://api.example.com/v1）："; read -r BASE_URL
			printf "模型名（例如 gpt-4o-mini）："; read -r MODEL
			;;
		0) : ;;
		*) warn "未知选项，保留现有设置" ;;
	esac

	case "$BASE_URL" in
		http://localhost*|http://127.0.0.1*) : ;;
		*)
			if [ -n "$API_KEY" ]; then
				printf "API Key（回车保留已保存 / 已检测到的 key）："
			else
				printf "API Key："
			fi
			read -r -s KEY_INPUT; echo ""
			[ -n "$KEY_INPUT" ] && API_KEY="$KEY_INPUT"
			;;
	esac
fi

[ -n "$BASE_URL" ] || BASE_URL="https://api.deepseek.com"
[ -n "$MODEL" ] || MODEL="deepseek-chat"

python3 - "$CONFIG" "$BASE_URL" "$MODEL" "$API_KEY" <<'PY'
import json, os, sys
path, base, model, key = sys.argv[1:5]
cfg = {}
if os.path.exists(path):
    try:
        cfg = json.load(open(path))
    except Exception:
        cfg = {}
if not key and "opencode.ai/inference/go" in base:
    import sqlite3
    key = os.environ.get("OPENCODE_GO_API_KEY") or os.environ.get("OPENCODE_API_KEY") or ""
    db = os.path.expanduser("~/.local/share/opencode/opencode.db")
    if not key and os.path.exists(db):
        try:
            con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
            try:
                rows = con.execute(
                    "SELECT value FROM credential WHERE active = 1 "
                    "AND integration_id IN ('opencode', 'opencode-go') "
                    "ORDER BY time_updated DESC"
                ).fetchall()
            finally:
                con.close()
            for (raw,) in rows:
                try:
                    val = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(val, dict):
                    key = val.get("key") or val.get("access") or val.get("token") or ""
                    if key:
                        break
        except sqlite3.Error:
            key = ""
    if not key:
        try:
            auth = json.load(open(os.path.expanduser("~/.local/share/opencode/auth.json")))
            entry = auth.get("opencode-go") or {}
            key = entry.get("key") or entry.get("access") or ""
        except Exception:
            key = ""
cfg.update({"base_url": base, "model": model, "api_key": key})
cfg.setdefault("batch_size", 16)
cfg.setdefault("max_text_chars", 4000)
cfg.setdefault("temperature", 0.2)
with open(path, "w") as f:
    json.dump(cfg, f, ensure_ascii=False, indent=2)
os.chmod(path, 0o600)
print("配置已写入")
PY

if [ -z "$API_KEY" ] && [ "${BASE_URL#*localhost}" = "$BASE_URL" ]; then
	warn "没有填 API key，翻译会失败。OpenCode Go 可设为环境变量 OPENCODE_GO_API_KEY，或之后编辑 $CONFIG 再运行 ./install.sh --yes"
fi

# ---------------------------------------------------------------- 安装文件

info "安装服务与主题…"
cp "$REPO_DIR/server.py" "$APP_DIR/server.py"
rm -rf "$APP_DIR/theme"
cp -R "$REPO_DIR/theme" "$APP_DIR/theme"
chmod +x "$APP_DIR/server.py"

if [ -d "$HOME/Library/Containers/$BUNDLE_ID/Data" ]; then
	THEMES_DIR="$HOME/Library/Containers/$BUNDLE_ID/Data/Library/Application Support/NetNewsWire/Themes"
else
	THEMES_DIR="$HOME/Library/Application Support/NetNewsWire/Themes"
fi
mkdir -p "$THEMES_DIR"
rm -rf "$THEMES_DIR/$THEME_NAME.nnwtheme"
cp -R "$REPO_DIR/theme/NNW Bilingual.nnwtheme" "$THEMES_DIR/$THEME_NAME.nnwtheme"
ok "主题已安装到 $THEMES_DIR"

mkdir -p "$HOME/.local/bin"
cp "$REPO_DIR/bin/nnw-translate" "$HOME/.local/bin/nnw-translate"
chmod +x "$HOME/.local/bin/nnw-translate"
PATH_OK=0
echo ":$PATH:" | grep -q ":$HOME/.local/bin:" && PATH_OK=1
for rc in "$HOME/.zshrc" "$HOME/.zprofile" "$HOME/.bash_profile" "$HOME/.profile"; do
	[ -f "$rc" ] && grep -q "\.local/bin" "$rc" 2>/dev/null && PATH_OK=1
done
if [ "$PATH_OK" -eq 0 ]; then
	warn "~/.local/bin 不在 PATH 里，把下面这行加到 ~/.zshrc："
	echo '  export PATH="$HOME/.local/bin:$PATH"'
fi

# ---------------------------------------------------------------- 开机自启

info "注册开机自启…"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>Label</key><string>$LABEL</string>
	<key>ProgramArguments</key>
	<array>
		<string>$PYTHON</string>
		<string>$APP_DIR/server.py</string>
	</array>
	<key>WorkingDirectory</key><string>$APP_DIR</string>
	<key>RunAtLoad</key><true/>
	<key>KeepAlive</key><true/>
	<key>StandardOutPath</key><string>$LOG_DIR/server.log</string>
	<key>StandardErrorPath</key><string>$LOG_DIR/server.err.log</string>
	<key>EnvironmentVariables</key>
	<dict><key>PATH</key><string>/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin:/opt/homebrew/bin</string></dict>
</dict>
</plist>
EOF

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
# 兼容早期版本用过的 label
launchctl bootout "gui/$(id -u)/com.hunnry.nnwtranslate" 2>/dev/null || true
rm -f "$HOME/Library/LaunchAgents/com.hunnry.nnwtranslate.plist" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
sleep 3
ok "服务已启动"

# ---------------------------------------------------------------- 设为当前主题

defaults write "$BUNDLE_ID" currentThemeName -string "$THEME_NAME"

# ---------------------------------------------------------------- 验证

info "验证服务…"
sleep 1
HEALTH="$(curl -sk -m 5 "https://127.0.0.1:$PORT/health" || true)"
if echo "$HEALTH" | grep -q '"ok": true'; then
	ok "服务正常：$HEALTH"
else
	fail "服务没起来。看日志：tail -n 50 $LOG_DIR/server.log"
fi

echo ""
echo "────────────────────────────────────────────"
ok "安装完成"
echo ""
echo "  下一步：退出并重新打开 NetNewsWire。"
echo "  打开任意英文文章，几秒后每段英文下面会出现中文。"
echo "  右上角「中」按钮可以隐藏 / 显示译文。"
echo ""
echo "  管理服务：nnw-translate status | restart | stop | log"
echo "  配置文件：$CONFIG"
echo "  阅读说明：$REPO_DIR/README.md"
echo "────────────────────────────────────────────"
