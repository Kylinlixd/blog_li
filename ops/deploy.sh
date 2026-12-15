#!/usr/bin/env bash
#
# 后端部署：备份 → 同步 → 校验 → 跑回归测试 → 重启 → 健康检查
#
# 用法（在仓库根目录执行）：
#   ops/deploy.sh [server]        # server 默认 blog-server（见 ~/.ssh/config）
#
# 说明：
#   - 同步使用 --delete，让远端与仓库保持一致；执行前一定先备份（本脚本会做）
#   - 不同步 .env / .venv / media / .cache / 数据库，避免覆盖服务器上的环境配置
#   - 校验或测试失败会直接中断，不会重启服务
set -euo pipefail

SERVER="${1:-blog-server}"
REMOTE_DIR=/opt/blog_li
STAMP="$(date +%Y%m%d-%H%M%S)"
BACKUP_DIR="/opt/blog_li-backups/deploy-${STAMP}"

echo "==> 1/6 备份远端代码到 ${BACKUP_DIR}"
ssh "$SERVER" "set -e; mkdir -p '${BACKUP_DIR}'; cd '${REMOTE_DIR}'; \
  tar czf '${BACKUP_DIR}/code-before-${STAMP}.tgz' --exclude='__pycache__' blog apps manage.py requirements.txt ops; \
  ls -lh '${BACKUP_DIR}/code-before-${STAMP}.tgz'"

echo "==> 2/6 同步代码"
rsync -az --delete \
  --exclude='__pycache__' --exclude='*.pyc' \
  --exclude='.env' --exclude='.venv' --exclude='media' --exclude='.cache' --exclude='db.sqlite3' \
  blog apps manage.py requirements.txt ops \
  "${SERVER}:${REMOTE_DIR}/"

echo "==> 3/6 远端 Django 检查"
ssh "$SERVER" "cd '${REMOTE_DIR}' && set -a && . ./.env && set +a && .venv/bin/python manage.py check"

echo "==> 3.5/6 数据库迁移"
ssh "$SERVER" "cd '${REMOTE_DIR}' && set -a && . ./.env && set +a && .venv/bin/python manage.py migrate --no-input"

echo "==> 4/6 远端回归测试"
# DJANGO_CACHE_DIR 必须与生产 .cache 隔离：回归测试以 root 运行，
# 一旦把 root 属主的缓存文件写进生产缓存目录，blog 用户的 gunicorn
# 读取时会 PermissionError，所有走缓存的接口（限流/搜索/评论）500。
ssh "$SERVER" "cd '${REMOTE_DIR}' && set -a && . ./.env && set +a && PYTHONDONTWRITEBYTECODE=1 DJANGO_CACHE_DIR=/tmp/blog-li-test-cache .venv/bin/python manage.py test apps.dynamic.tests_audit_fixes 2>&1 | tail -4"

echo "==> 5/6 重启服务"
ssh "$SERVER" "systemctl restart blog-li && sleep 4 && echo -n 'blog-li: ' && systemctl is-active blog-li"

echo "==> 6/6 健康检查（服务器本地）"
# 公开接口会拦截 curl/python-requests 等脚本 UA，健康检查使用普通浏览器 UA
HEALTH_UA='Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36'
ssh "$SERVER" "curl -s -o /dev/null -w 'api: %{http_code}\n' -A '$HEALTH_UA' -H 'Host: leexd.top' -H 'X-Forwarded-Proto: https' http://127.0.0.1:8000/api/blog/dynamics/; curl -s -o /dev/null -w 'search: %{http_code}\n' -A '$HEALTH_UA' -H 'Host: leexd.top' -H 'X-Forwarded-Proto: https' 'http://127.0.0.1:8000/api/blog/search/?keyword=blog&pageSize=1'"

echo
echo "部署完成。回滚命令："
echo "  ops/rollback.sh ${BACKUP_DIR}/code-before-${STAMP}.tgz ${SERVER}"
