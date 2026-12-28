# phone-mirror

Cliente ligero estilo [Handset](https://github.com/davidamunga/handset) para espejar y controlar un teléfono Android en **Linux/X11** dentro de un marco realista (con esquinas redondeadas, cámara *punch-hole*, *Magic Capsule* o *notch*) y barra lateral flotante, usando [`scrcpy`](https://github.com/Genymobile/scrcpy) oficial.

## Ventajas

- **100% local y auditable:** solo Python (stdlib + GTK 3 + Cairo + Pillow) y llamadas directas a `scrcpy`, `adb` y `ffmpeg` instalados en tu sistema. Sin binarios de terceros, sin red ni telemetría.
- **Ultra ligero:** sin PNGs embebidas ni dependencias pesadas; cada marco se genera bajo demanda en caché (`~75 KB` por marco).
- **Decodificación por hardware:** mantiene el rendimiento nativo de `scrcpy` (OpenGL + VA-API) sin hacer *reparenting* de la ventana SDL.
- **Escalable a nuevos modelos:** catálogo declarativo en JSON (`devices.json` y `~/.config/phone-mirror/devices.json`), además de detección automática (`--frame auto`) mediante `ro.product.model` y `dumpsys display`.
- **Controles completos estilo Handset:** barra lateral flotante tipo píldora (Atrás, Inicio, Recientes, Encendido, Volumen, Notificaciones, Captura con marco al portapapeles, Grabación MP4, Rotar, Cambiar marco, Abrir app, Minimizar `—`, Cerrar).

## Requisitos

- Sesión **Linux X11** (o XWayland con `DISPLAY` configurado) y compositor con soporte RGBA.
- **`scrcpy`** oficial en `PATH` o en `~/.local/bin/scrcpy` ([releases](https://github.com/Genymobile/scrcpy/releases)).
- **`adb`** en `PATH` o en `~/Android/Sdk/platform-tools/adb` (con *Depuración USB* activada en el teléfono).
- **`python3`** con **`python3-gi`**, **`gir1.2-gtk-3.0`**, **`python3-cairo`** y **`python3-pil`** (Pillow).
- **Opcionales:**
  - `ffmpeg` (con soporte `x11grab` y `libx264`) para grabar video MP4.
  - `xdg-open` para abrir capturas y carpetas desde el toast o el menú contextual.

En Debian/Ubuntu:

```bash
sudo apt install python3-gi python3-cairo python3-pil gir1.2-gtk-3.0 adb ffmpeg xdg-utils
```

## Instalación

```bash
git clone https://github.com/glender222/phone-mirror.git
cd phone-mirror
./install.sh
```

`install.sh` verifica dependencias y crea el enlace simbólico `~/.local/bin/phone-mirror` apuntando a `src/phone_frame.py`.

## Uso diario

```bash
phone-mirror                     # Detecta el modelo conectado y abre con barra lateral
phone-mirror --no-toolbar        # Solo el teléfono con su marco
phone-mirror --list-frames       # Lista todos los modelos y colores disponibles
phone-mirror --frame honor-x8b-titanium
phone-mirror --frame obsidian    # Estilo Pixel / punch-hole
phone-mirror --frame none        # Sin marco (solo pantalla redondeada)
```

### Flags principales

| Flag | Descripción |
|---|---|
| `--serial`, `-s` | Serial ADB cuando hay varios dispositivos conectados. |
| `--frame`, `-f` | Marco inicial (`auto`, `honor-x8b-midnight`, `obsidian`, `island-titanium`, `none`, etc.). |
| `--list-frames` | Muestra todos los modelos y variantes disponibles y sale. |
| `--max-size`, `-m` | Resolución máxima enviada por `scrcpy` (por defecto: `1920`). |
| `--bitrate`, `-b` | Bitrate de video (por defecto: `16M`). |
| `--codec` | Códec de video para `scrcpy` (p. ej. `h264`, `h265`). |
| `--encoder` | Encoder `MediaCodec` específico (p. ej. `c2.android.avc.encoder` para `1080×2412` nativo). |
| `--max-fps` | Límite de FPS de captura. |
| `--screen-width` | Ancho visual en pantalla (por defecto: `429`, escalado 2× de `858×1920`). |
| `--screen-height` | Alto visual en pantalla (calcula el ancho proporcionalmente). |
| `--toolbar` / `--no-toolbar` | Fuerza mostrar u ocultar la barra lateral flotante. |
| `--always-on-top` / `--no-always-on-top` | Controla si la ventana permanece siempre encima. |
| `--audio` | Activa el audio del dispositivo (por defecto va silenciado). |
| `-w`, `--stay-awake` | Mantiene el teléfono despierto mientras está conectado. |
| `-S`, `--turn-screen-off` | Apaga la pantalla física del teléfono mientras se espeja. |
| `--version` | Muestra la versión de `phone-mirror` y del generador de marcos. |

- **Mover el teléfono:** arrastra desde el bisel metálico; toda el área interior de la pantalla es *click-through* directo a `scrcpy`.
- **Menú contextual:** clic derecho en el bisel o botón `···` de la barra lateral (incluye **Siempre encima** y **Minimizar**).

## Agregar o escalar a nuevos modelos

Con `--frame auto`, el programa consulta `ro.product.model` y `dumpsys display`:
1. Si el modelo coincide con alguna entrada de `devices.json` (por ejemplo `LLY-LX3`, `LLY-LX1` o `LLY-LX2` → `honor-x8b`), usa ese perfil exacto.
2. Si conectas un modelo Android no registrado, genera automáticamente un marco con su resolución, radio de esquinas y recorte (`DisplayCutout`) reales.

Para registrar un modelo fijo personalizado sin editar el repositorio, crea `~/.config/phone-mirror/devices.json` (fusiona y sobrescribe por `id`):

```json
{
  "schema_version": 1,
  "devices": [
    {
      "id": "mi-telefono",
      "label": "Mi Teléfono",
      "models": ["SM-A556E"],
      "screen": [1080, 2340],
      "radius": 96,
      "bezel": [24, 24, 24, 26],
      "rail": 13,
      "cutout": "punch",
      "cutout_rect": [505, 22, 575, 92],
      "buttons": [["r", 520, 170], ["r", 800, 300]],
      "body_inset": 8,
      "body_radius": 0,
      "rugged": false,
      "colours": {
        "obsidian": [[92, 95, 102], [28, 29, 33], [6, 6, 8]]
      }
    }
  ]
}
```

Los tipos de `cutout` soportados son: `none`, `punch`, `pill`, `island`, `notch`, `drop`, `home`, `tablet`, `fold`, `flip` y `rugged-top`.

## Estructura del proyecto

```text
phone-mirror/
├── devices.json         # Catálogo declarativo de modelos y colores
├── install.sh           # Comprueba dependencias y crea el symlink en ~/.local/bin
├── src/
│   ├── make_frames.py   # Generador PNG + .frame bajo demanda (adaptado de Handset)
│   └── phone_frame.py   # Ventana overlay GTK 3/Cairo, barra lateral, capturas y MP4
├── LICENSE              # Apache License 2.0
├── NOTICE               # Atribución a Handset y scrcpy
└── README.md
```

### Rutas en tiempo de ejecución

- Configuración persistente: `~/.config/phone-mirror/settings.json`
- Perfiles de usuario (opcional): `~/.config/phone-mirror/devices.json`
- Caché de marcos generados: `~/.cache/phone-mirror/frames/`
- Capturas con marco: `~/Pictures/phone-mirror/`
- Grabaciones MP4: `~/Videos/phone-mirror/`

## Desinstalación

```bash
rm -f ~/.local/bin/phone-mirror
rm -rf ~/.cache/phone-mirror ~/.config/phone-mirror
```

Y elimina la carpeta clonada de `phone-mirror` cuando quieras.

## Créditos y licencia

- Licenciado bajo **Apache License 2.0** (ver [LICENSE](LICENSE) y [NOTICE](NOTICE)).
- `src/make_frames.py` está basado en `frames/make_frames.py` de [Handset](https://github.com/davidamunga/handset) (Copyright 2026 David Amunga, Apache-2.0).
- Utiliza [`scrcpy`](https://github.com/Genymobile/scrcpy) (Genymobile, Apache-2.0) instalado por el usuario; proyecto independiente sin afiliación con Genymobile ni Handset.
