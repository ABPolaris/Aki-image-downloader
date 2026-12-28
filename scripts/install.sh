#!/bin/sh
# 安装或卸载 Aki-image-downloader 的用户级桌面集成（启动脚本 + .desktop + 图标）。
# 不做 Flatpak；只写当前用户的 ~/.local 目录。
set -eu

APP_ID="io.github.ABPolaris.AkiImageDownloader"
BIN_NAME="aki-image-downloader"

usage() {
    cat <<'EOF'
用法：scripts/install.sh [--uninstall]

  不带参数      安装启动脚本、桌面入口和图标到当前用户目录
  --uninstall   删除上面安装的启动脚本、桌面入口和图标
  -h, --help    显示本帮助
EOF
}

uninstall=0
case "${1:-}" in
    "")
        ;;
    --uninstall)
        uninstall=1
        ;;
    -h|--help)
        usage
        exit 0
        ;;
    *)
        printf '未知参数：%s\n' "$1" >&2
        usage >&2
        exit 2
        ;;
esac
if [ "$#" -gt 1 ]; then
    printf '参数过多。\n' >&2
    usage >&2
    exit 2
fi

if [ -z "${HOME:-}" ]; then
    printf '错误：HOME 未设置。\n' >&2
    exit 1
fi

# 定位仓库根目录（跟随 install.sh 自身的符号链接）。
script=$0
case $script in
    */*) ;;
    *)
        script=$(command -v "$script") || {
            printf '错误：无法定位 install.sh。\n' >&2
            exit 1
        }
        ;;
esac
while [ -L "$script" ]; do
    script_dir=$(CDPATH= cd -- "$(dirname -- "$script")" && pwd)
    link_target=$(readlink "$script")
    case $link_target in
        /*) script=$link_target ;;
        *) script=$script_dir/$link_target ;;
    esac
done
script_dir=$(CDPATH= cd -- "$(dirname -- "$script")" && pwd)
repo_root=$(CDPATH= cd -- "$script_dir/.." && pwd)

src_bin="$repo_root/bin/$BIN_NAME"
src_desktop="$repo_root/data/$APP_ID.desktop"
src_icon="$repo_root/data/icons/hicolor/scalable/apps/$APP_ID.svg"

dest_bin_dir="$HOME/.local/bin"
dest_apps_dir="$HOME/.local/share/applications"
dest_icons_dir="$HOME/.local/share/icons/hicolor/scalable/apps"
dest_bin="$dest_bin_dir/$BIN_NAME"
dest_desktop="$dest_apps_dir/$APP_ID.desktop"
dest_icon="$dest_icons_dir/$APP_ID.svg"

target_exists() {
    [ -e "$1" ] || [ -L "$1" ]
}

# 启动脚本用符号链接指向仓库：脚本自己会跟随符号链接定位仓库根目录，
# 这样仓库更新后无需重新安装。
install_link() {
    if target_exists "$2"; then
        printf '已存在，跳过：%s\n' "$2"
        return 0
    fi
    ln -s "$1" "$2"
    printf '已安装：%s\n' "$2"
}

install_copy() {
    if target_exists "$2"; then
        printf '已存在，跳过：%s\n' "$2"
        return 0
    fi
    cp "$1" "$2"
    chmod 0644 "$2"
    printf '已安装：%s\n' "$2"
}

remove_target() {
    if ! target_exists "$1"; then
        printf '不存在，跳过：%s\n' "$1"
        return 0
    fi
    if [ -d "$1" ] && [ ! -L "$1" ]; then
        printf '是目录，跳过：%s\n' "$1"
        return 0
    fi
    rm -f "$1"
    printf '已删除：%s\n' "$1"
}

if [ "$uninstall" -eq 1 ]; then
    printf '将卸载 %s：\n' "$BIN_NAME"
    printf '  删除启动脚本：%s\n' "$dest_bin"
    printf '  删除桌面入口：%s\n' "$dest_desktop"
    printf '  删除图标：%s\n' "$dest_icon"
    remove_target "$dest_bin"
    remove_target "$dest_desktop"
    remove_target "$dest_icon"
    exit 0
fi

for source_file in "$src_bin" "$src_desktop" "$src_icon"; do
    if [ ! -f "$source_file" ]; then
        printf '错误：找不到源文件 %s（请在仓库内运行本脚本）。\n' "$source_file" >&2
        exit 1
    fi
done

printf '将安装 %s：\n' "$BIN_NAME"
printf '  启动脚本：%s -> %s（符号链接）\n' "$src_bin" "$dest_bin"
printf '  桌面入口：%s -> %s\n' "$src_desktop" "$dest_desktop"
printf '  图标：%s -> %s\n' "$src_icon" "$dest_icon"

mkdir -p "$dest_bin_dir" "$dest_apps_dir" "$dest_icons_dir"
install_link "$src_bin" "$dest_bin"
install_copy "$src_desktop" "$dest_desktop"
install_copy "$src_icon" "$dest_icon"

printf '完成。若 %s 不在 PATH 中，请把该目录加入 PATH 后重新登录桌面。\n' "$dest_bin_dir"
