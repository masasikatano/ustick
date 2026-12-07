#!/bin/bash
# Oracle Cloud VM の cron から定期実行される更新スクリプト。
# crontab 例: 15 9 * * 2-6 ~/ustick/run_update.sh >> ~/ustick/update.log 2>&1
# 米国通常引け（冬 06:00 JST）後・夜間セッション開始（冬 11:00／夏 10:00 JST）前に終わらせるため。夏時間でも同じ設定で通年運用する。
set -e
cd "$(dirname "$0")"

git fetch origin && git reset --hard origin/main   # リポジトリ最新化

.venv/bin/python -m src.update

git add docs/data/latest.json data/*.txt data/sectors.json
if git diff --cached --quiet; then
  echo "no changes"
  exit 0
fi
git -c user.name="oracle-cron" -c user.email="oracle-cron@users.noreply.github.com" \
    commit -m "chore: update latest.json [skip ci]"
git push origin main
