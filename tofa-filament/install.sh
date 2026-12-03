#!/bin/sh
# TOFA3D Filament — установка / обновление на CasaOS
# Запуск: sudo sh /DATA/AppData/tofa-filament/install.sh
# ВНИМАНИЕ: если приложение установлено через CasaOS (casaos-compose.yaml), этот скрипт НЕ запускай —
# для обновления просто замени файлы и нажми «Перезапустить» в CasaOS.
set -e
APP=/DATA/AppData/tofa-filament
PORT=7914
mkdir -p "$APP/data"
[ -f /etc/tofa/report.json ] || { mkdir -p /etc/tofa; echo "{}" > /etc/tofa/report.json; }
docker rm -f tofa-filament >/dev/null 2>&1 || true
docker run -d --name tofa-filament --restart unless-stopped \
  -p $PORT:8080 \
  -e TZ=Europe/Budapest \
  -v "$APP:/app:ro" \
  -v /etc/tofa/report.json:/config/report.json:ro \
  -v "$APP/data:/data" \
  -w /app --memory 192m \
  python:3.12-alpine python -u /app/server.py
sleep 3
if wget -qO- http://127.0.0.1:$PORT/api/health >/dev/null 2>&1; then
  echo "OK → http://$(hostname -I | awk '{print $1}'):$PORT"
else
  echo "Не отвечает, смотри: docker logs tofa-filament"
fi
