# Guía sencilla: Monitor de cambios en operadoras (por correo, cada 4 horas)

No necesitas saber programar ni entender Python para ponerlo en marcha. Aquí tienes todo explicado paso a paso y sin tecnicismos.

## 1. Qué ya está hecho y registrado

Se han descubierto y registrado **todas las URLs públicas** de los sitemaps de las 7 operadoras accesibles:

| Operadora | URLs registradas | Estado |
|---|---:|---|
| **Adamo** | 4.384 | Registrada (fibra/municipios, tarifas, móvil, TV, roaming, etc.) |
| **Vodafone** | 3.062 | Registrada (18 sub-sitemaps) |
| **Movistar** | 1.635 | Registrada |
| **Lowi** | 1.548 | Registrada (incluye blog y asistencia de roaming) |
| **Avatel** | 1.244 | Registrada (11 sub-sitemaps) |
| **Yoigo** | 584 | Registrada (incluye ayuda y novedades) |
| **Finetwork** | 129 | Registrada |
| **O2** (`o2online.es`) | — | **Excluida** (protegida con CAPTCHA de verificación humana AWS WAF) |
| **Total activo** | **12.586** | Guardado en `data/urls_registradas.csv` y `.json` |

El programa (`monitor.py`) detecta:
- **Páginas nuevas o eliminadas** en los sitemaps.
- **Cualquier cambio de texto** en las páginas (por ejemplo: `+5 GB`, cambio de precio, añadir o quitar un país de roaming, permanencias, TV, etc.).
- Marca con una estrella ⭐ los cambios que contienen palabras clave de telecomunicaciones (`GB`, `€`, `roaming`, `países`, `tarifa`, `fibra`, `móvil`, `TV`, `permanencia`, etc.).
- Te envía un correo en formato fácil de leer mostrando **antes (en rojo)** y **después (en verde)**.

*(Nota: la lista completa de las 12.586 URLs la puedes abrir en Excel desde `data/urls_registradas.csv`.)*

---

## 2. Cómo recibir los correos gratis cada 4 horas (sin tener el PC encendido)

La forma más sencilla y gratuita es usar **GitHub** (que actúa como un "ordenador en la nube" gratuito) junto con tu **Gmail**:

### Paso A: Crear una "Contraseña de aplicación" en Gmail
No uses tu contraseña normal de Gmail.
1. Entra en tu cuenta de Google → **Seguridad**.
2. Asegúrate de tener activada la **Verificación en 2 pasos**.
3. Busca **"Contraseñas de aplicaciones"**.
4. Ponle un nombre (por ejemplo: `Monitor Operadoras`) y copia la clave de 16 letras que te genera.

### Paso B: Subir esta carpeta a GitHub
1. Crea una cuenta gratuita en [github.com](https://github.com) (o si conectas GitHub en este chat, puedo crearte el repositorio y subirlo por ti).
2. Crea un repositorio nuevo llamado `monitor-operadoras`.
   - **Consejo importante:** si lo pones **Público**, GitHub Actions es **100% gratis sin límite de minutos**. (Tu correo y contraseña **nunca** serán públicos porque se guardan en *Secrets* cifrados.)
   - Si lo pones **Privado**, GitHub te da 2.000 minutos gratis al mes. Revisar las 12.586 URLs cada 4 horas puede superar ese límite; en ese caso puedes cambiar la frecuencia a cada 8-12 horas o revisar solo las categorías comerciales (`tarifas`, `roaming`, `movil`, `fibra`, `tv`).
3. Sube los archivos de esta carpeta (incluyendo `.github/workflows/monitor.yml`).

### Paso C: Guardar tu correo y clave en los "Secrets"
En tu repositorio de GitHub:
1. Ve a **Settings** → **Secrets and variables** → **Actions** → **New repository secret**.
2. Crea estos 3 valores:
   - `SMTP_USER` → tu correo de Gmail (ej: `tunombre@gmail.com`)
   - `SMTP_PASS` → la contraseña de aplicación de 16 letras del Paso A
   - `EMAIL_TO` → el correo donde quieres recibir las alertas (puede ser el mismo)

### Paso D: Activarlo
1. Ve a la pestaña **Actions** en tu repositorio.
2. Selecciona **"Monitor de Operadoras (cada 4 horas)"**.
3. La primera vez pulsa **Run workflow** para guardar la "foto inicial" de todas las páginas.
4. A partir de ahí se ejecutará **automáticamente cada 4 horas** y te enviará un correo cada vez que detecte cambios.

---

## 3. Alternativa si NO quieres usar GitHub en absoluto

Si prefieres no tocar GitHub ni correos SMTP, existen servicios web donde solo pegas las URLs y pones tu email:
- **Visualping** (visualping.io)
- **Distill.io** (extensión de Chrome/Firefox o nube)
- **ChangeTower** (changetower.com)

La desventaja es que sus planes gratuitos suelen limitar bastante el número de páginas y revisiones al mes (no permiten revisar 12.586 URLs gratis cada 4 horas), así que en esos servicios tendrías que vigilar solo las páginas clave (por ejemplo, las de tarifas principales y roaming).

---

## 4. Sobre O2 (`o2online.es`)

La web de O2 tiene activado un **CAPTCHA de verificación humana** (AWS WAF, código HTTP 405). Por seguridad y normas técnicas, ningún sistema automático puede saltarse esa verificación, así que esa operadora debe revisarse manualmente.
