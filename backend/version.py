"""微信归档应用名称、版本号与更新发布源唯一数据源。

所有 Python 后台模块、离线导出页面、原生桌面宿主打包、应用内热更新与 GitHub Release
元数据均由此处统一读取。
"""

APP_NAME = "微信归档"
APP_VERSION = "2.1.0"
# 当前前端热更包兼容的最低后端核心版本；仅改动前端 UI 时保持不变即可触发无重启秒级热更新
MIN_BACKEND_VERSION = "2.1.0"
GITHUB_REPO = "bytedo/wxarchive"
GITHUB_BRANCH = "main"
RELEASE_SLUG = "wxarchive"
CHANGELOG_FILENAME = "CHANGELOG.md"
UI_HOT_PACKAGE_PREFIX = "wxarchive_ui_v"
