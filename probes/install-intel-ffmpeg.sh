#!/bin/bash
# Только инструменты проверки на одноразовом Intel runner, не содержимое app.
set -euo pipefail

evidence="${1:?Нужна папка доказательств}"
: "${RUNNER_TEMP:?Нужна временная папка runner}"
[[ "$(uname -m)" == x86_64 ]]
mkdir -p "$evidence"
download_dir="$(mktemp -d "$RUNNER_TEMP/uchenik-ffmpeg.XXXXXX")"
bin="$RUNNER_TEMP/uchenik-audio-tools"
mkdir -p "$bin"
saw_429=0

# Первая попытка и ровно три повтора; 429 не вызывает бесконечного ожидания.
download() {
  local url="$1" destination="$2" label="$3" attempt http rc
  for attempt in 1 2 3 4; do
    if http="$(curl --fail --location --connect-timeout 15 --max-time 45 \
        --write-out '%{http_code}' "$url" -o "$destination")"; then
      rc=0
    else
      rc=$?
    fi
    printf 'source=%s attempt=%s/4 http=%s curl_exit=%s\n' "$label" "$attempt" "$http" "$rc"
    if [[ "$rc" == 0 && "$http" == 200 ]]; then return 0; fi
    if [[ "$label" == evermeet && "$http" == 429 ]]; then saw_429=1; fi
    if [[ "$attempt" != 4 ]]; then sleep 5; fi
  done
  return 1
}

archive="$download_dir/ffmpeg-9.1.zip"
if download https://evermeet.cx/ffmpeg/ffmpeg-9.1.zip "$archive" evermeet; then
  # Evermeet 9.1: GPG-подпись проверена перед закреплением этой SHA256.
  # Ключ: 20F6EA3E0CFD6B4C53447A73476C4B611A660874.
  echo '9962f7b3c01af9ac89673c91df9ef998343a280ac0857c295e2d2a301820598a  '"$archive" | shasum -a 256 -c - | tee "$evidence/ffmpeg-sha256-check.txt"
  printf 'evermeet ffmpeg-9.1.zip\n' > "$evidence/ffmpeg-source.txt"
  unzip -j "$archive" ffmpeg -d "$bin"
else
  if [[ "$saw_429" != 1 ]]; then
    echo 'Основной источник недоступен без HTTP 429; загрузка не подтверждена.' >&2
    exit 1
  fi
  echo 'Основной источник вернул HTTP 429; используем закреплённый GitHub release.'
  archive="$download_dir/ffmpeg-darwin-x64.gz"
  download https://github.com/eugeneware/ffmpeg-static/releases/download/b6.1.1/ffmpeg-darwin-x64.gz "$archive" github-release
  # SHA256 опубликован в GitHub release API для этого фиксированного asset.
  echo '929b375c1182d956c51f7ac25e0b2b0411fb01f6f407aa15c9758efeb4242106  '"$archive" | shasum -a 256 -c - | tee "$evidence/ffmpeg-sha256-check.txt"
  printf 'github eugeneware/ffmpeg-static b6.1.1 ffmpeg-darwin-x64.gz\n' > "$evidence/ffmpeg-source.txt"
  gzip -dc "$archive" > "$bin/ffmpeg"
fi
chmod +x "$bin/ffmpeg"
file "$bin/ffmpeg" | tee "$evidence/ffmpeg-architecture.txt"
grep -F x86_64 "$evidence/ffmpeg-architecture.txt"
# До проверки SHA256 бинарник не запускается.
"$bin/ffmpeg" -version > "$evidence/ffmpeg-download-version.txt" 2>&1
"$bin/ffmpeg" -hide_banner -devices > "$evidence/ffmpeg-download-devices.txt" 2>&1
grep -E ' D[ .]+avfoundation' "$evidence/ffmpeg-download-devices.txt"
