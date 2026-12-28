#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${HOME}/.local/bin"
LINK_PATH="${BIN_DIR}/phone-mirror"

echo "Verificando dependencias para phone-mirror..."

missing_req=0

if ! command -v python3 >/dev/null 2>&1; then
  echo "  [FALTA] python3"
  missing_req=1
else
  echo "  [OK] python3 ($(python3 --version 2>&1))"
  if python3 - <<'PY' >/dev/null 2>&1
import cairo
import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, Gtk  # noqa: F401
from PIL import Image  # noqa: F401
PY
  then
    echo "  [OK] Módulos Python (gi/GTK 3.0, cairo, Pillow)"
  else
    echo "  [FALTA] Módulos Python requeridos: gi (GTK 3.0), cairo y/o Pillow"
    echo "          En Debian/Ubuntu: sudo apt install python3-gi python3-cairo python3-pil gir1.2-gtk-3.0"
    missing_req=1
  fi
fi

if command -v adb >/dev/null 2>&1 || [ -x "${HOME}/Android/Sdk/platform-tools/adb" ]; then
  echo "  [OK] adb"
else
  echo "  [FALTA] adb (instala Android platform-tools o 'sudo apt install adb')"
  missing_req=1
fi

if command -v scrcpy >/dev/null 2>&1 || [ -x "${HOME}/.local/bin/scrcpy" ]; then
  echo "  [OK] scrcpy"
else
  echo "  [FALTA] scrcpy (https://github.com/Genymobile/scrcpy/releases)"
  missing_req=1
fi

if [ "${missing_req}" -ne 0 ]; then
  echo ""
  echo "Aviso: hay dependencias requeridas faltantes; se instalará el enlace igualmente."
fi

echo "Dependencias opcionales:"
if command -v ffmpeg >/dev/null 2>&1; then
  echo "  [OK] ffmpeg (grabación MP4 habilitada)"
else
  echo "  [OPCIONAL] ffmpeg no encontrado (solo necesario para grabar video MP4)"
fi

if command -v xdg-open >/dev/null 2>&1; then
  echo "  [OK] xdg-open (abrir capturas y carpetas)"
else
  echo "  [OPCIONAL] xdg-open no encontrado (para abrir capturas desde el toast/menú)"
fi

chmod +x "$REPO_DIR/src/phone_frame.py" "$REPO_DIR/src/make_frames.py"
mkdir -p "$BIN_DIR"
ln -sfn "$REPO_DIR/src/phone_frame.py" "$LINK_PATH"

echo ""
echo "Instalado: $LINK_PATH -> $REPO_DIR/src/phone_frame.py"

case ":${PATH}:" in
  *":${BIN_DIR}:"*)
    echo "Ejecuta 'phone-mirror' para iniciar (o 'phone-mirror --list-frames' para ver los modelos)."
    ;;
  *)
    echo "Nota: ${BIN_DIR} no está en tu PATH. Añade esta línea a tu ~/.bashrc o ~/.zshrc:"
    echo "  export PATH=\"\$HOME/.local/bin:\$PATH\""
    ;;
esac
