#!/bin/sh
# Renderiza o brand kit ClipIA: HTML -> PNG via Chrome headless.
set -e
SRC="$(cd "$(dirname "$0")" && pwd)"
OUT="$(cd "$SRC/.." && pwd)"
CHROME="/c/Program Files/Google/Chrome/Application/chrome.exe"

# 1) Fontes locais (uma vez)
if [ ! -f "$SRC/fonts/fonts.css" ]; then
  mkdir -p "$SRC/fonts"
  UA="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
  curl -sfL -A "$UA" \
    "https://fonts.googleapis.com/css2?family=Geist:wght@400..800&family=Sora:wght@400..800&display=block" \
    -o "$SRC/fonts/gf.css"
  grep -o 'https://fonts.gstatic.com/[^)]*' "$SRC/fonts/gf.css" | sort -u | while read -r u; do
    curl -sfL "$u" -o "$SRC/fonts/$(basename "$u")"
  done
  sed -E 's#https://fonts\.gstatic\.com/[^)]*/([^/)]+)#\1#g' "$SRC/fonts/gf.css" > "$SRC/fonts/fonts.css"
fi

render() { # html_com_query largura altura saida
  url="file:///$(echo "$SRC" | sed 's#^/c#C:#')/$1"
  "$CHROME" --headless=new --disable-gpu --hide-scrollbars \
    --allow-file-access-from-files --force-device-scale-factor=1 \
    --force-color-profile=srgb --default-background-color=00000000 \
    --window-size="$2,$3" --virtual-time-budget=4000 \
    --screenshot="$OUT/$4" "$url" 2>/dev/null
  echo "ok $4"
}

render "logo-mark.html"                 1024 1024 "logo-mark-1024.png"
render "logo-mark.html"                  512  512 "logo-mark-512.png"
render "logo-horizontal.html?v=dark"    1600  452 "logo-horizontal-on-dark-1600.png"
render "logo-horizontal.html?v=light"   1600  452 "logo-horizontal-on-light-1600.png"
render "logo-bug-video.html"             720  184 "logo-bug-video-720.png"
render "instagram-avatar.html"          1080 1080 "instagram-avatar-1080.png"
render "video-cover.html?v=education"   1080 1920 "video-cover-education-1080x1920.png"
render "video-cover.html?v=product"     1080 1920 "video-cover-product-1080x1920.png"
render "video-cover.html?v=proof"       1080 1920 "video-cover-proof-1080x1920.png"
render "video-cover.html?v=editable"    1080 1920 "video-cover-editable-1080x1920.png"
render "video-cover.html?v=youtube-ia"  1080 1920 "video-cover-youtube-ia-1080x1920.png"
render "post-square.html"               1080 1080 "post-square-1080.png"
render "story-template.html"            1080 1920 "story-template-1080x1920.png"
render "youtube-thumbnail.html"         1280  720 "youtube-thumbnail-1280x720.png"
render "background.html?v=clean"        1080 1920 "background-vertical-clean-1080x1920.png"
render "background.html?v=grid"         1080 1920 "background-vertical-grid-1080x1920.png"
