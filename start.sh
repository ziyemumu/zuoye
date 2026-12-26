#!/usr/bin/env sh
# SlowQuery Lab 启动脚本（Linux / macOS）
# 用法： ./start.sh            本机运行并尝试打开浏览器
#        ./start.sh --port 9000
# 公网部署建议： python3 app.py --host 0.0.0.0 --port $PORT
set -e
cd "$(dirname "$0")"
export PYTHONIOENCODING=utf-8
exec python3 app.py --open "$@"
