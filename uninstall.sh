#!/bin/bash
#
# NetNewsWire 中英对照 —— 卸载脚本
#
#   ./uninstall.sh          卸载服务和主题，保留配置和缓存
#   ./uninstall.sh --purge  连配置、缓存、证书一起删掉
#
set -uo pipefail

DATA_DIR="$HOME/.nnw-translate"
PLIST="$HOME/Library/LaunchAgents/com.nnwtranslate.server.plist"
LABEL="com.nnwtranslate.server"
THEME_NAME="中英对照"
PURGE=0
[ "${1:-}" = "--purge" ] && PURGE=1

info() { printf "\033[1;34m▸\033[0m %s\n" "$*"; }
ok()   { printf "\033[1;32m✓\033[0m %s\n" "$*"; }
warn() { printf "\033[1;33m!\033[0m %s\n" "$*"; }

info "停止服务…"
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootout "gui/$(id -u)/com.hunnry.nnwtranslate" 2>/dev/null || true
rm -f "$PLIST"
rm -f "$HOME/Library/LaunchAgents/com.hunnry.nnwtranslate.plist"
ok "服务已停止"

NNW_APP=""
for app in "/Applications/NetNewsWire.app" "$HOME/Applications/NetNewsWire.app"; do
	[ -d "$app" ] && { NNW_APP="$app"; break; }
done
if [ -z "$NNW_APP" ]; then
	NNW_APP="$(mdfind "kMDItemCFBundleIdentifier == 'com.ranchero.NetNewsWire-Evergreen' || kMDItemCFBundleIdentifier == 'com.ranchero.NetNewsWire'" 2>/dev/null | head -1 || true)"
fi

if [ -n "$NNW_APP" ] && [ -d "$NNW_APP" ]; then
	BUNDLE_ID="$(/usr/libexec/PlistBuddy -c "Print :CFBundleIdentifier" "$NNW_APP/Contents/Info.plist" 2>/dev/null || true)"
	if [ -n "$BUNDLE_ID" ]; then
		if [ -d "$HOME/Library/Containers/$BUNDLE_ID/Data" ]; then
			THEMES_DIR="$HOME/Library/Containers/$BUNDLE_ID/Data/Library/Application Support/NetNewsWire/Themes"
		else
			THEMES_DIR="$HOME/Library/Application Support/NetNewsWire/Themes"
		fi
		rm -rf "$THEMES_DIR/$THEME_NAME.nnwtheme"
		ok "主题已删除"

		defaults write "$BUNDLE_ID" currentThemeName -string "Default"
		ok "已切回默认主题"
	fi
fi

info "移除证书信任…"
if security find-certificate -c "NNW Local Translate CA" "$HOME/Library/Keychains/login.keychain-db" >/dev/null 2>&1; then
	security delete-certificate -c "NNW Local Translate CA" "$HOME/Library/Keychains/login.keychain-db" >/dev/null 2>&1 \
		&& ok "证书已从钥匙串移除" \
		|| warn "证书移除失败，可在「钥匙串访问」里手动删除 NNW Local Translate CA"
fi

if [ "$PURGE" -eq 1 ]; then
	rm -rf "$DATA_DIR"
	ok "配置、缓存、证书已删除"
else
	info "保留配置与缓存：$DATA_DIR（加 --purge 可一并删除）"
fi

echo ""
ok "卸载完成。重新打开 NetNewsWire 即回到默认主题。"
