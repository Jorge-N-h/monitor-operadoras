# Monitor de Operadoras (España)

Monitor automático que vigila **todas las URLs públicas de los sitemaps** (12.586 en total) de 7 operadoras españolas cada **4 horas** y te avisa por **correo electrónico** cuando detecta cambios (precios, GB, países de roaming, TV, fibra, nuevas páginas, etc.).

## Operadoras incluidas

| Operadora | URLs registradas | Estado |
|---|---:|---|
| **Adamo** | 4.384 | Activa |
| **Vodafone** | 3.062 | Activa |
| **Movistar** | 1.635 | Activa |
| **Lowi** | 1.548 | Activa |
| **Avatel** | 1.244 | Activa |
| **Yoigo** | 584 | Activa |
| **Finetwork** | 129 | Activa |
| **O2** (`o2online.es`) | — | Excluida (CAPTCHA humano de AWS WAF, HTTP 405) |

## Pasos finales para activar los correos (solo se hace una vez)

1. En tu cuenta de Gmail, activa la **Verificación en 2 pasos** y crea una **Contraseña de aplicación** (16 letras).
2. En este repositorio de GitHub ve a **Settings → Secrets and variables → Actions → New repository secret** y añade estos 3 valores:
   - `SMTP_USER`: tu correo de Gmail
   - `SMTP_PASS`: la contraseña de aplicación de 16 letras
   - `EMAIL_TO`: el correo donde quieres recibir las alertas
3. Ve a la pestaña **Actions** → **Monitor de Operadoras (cada 4 horas)** → **Run workflow**:
   - Primero elige `test-email` para comprobar que te llega el correo.
   - Después elige `full` para guardar la foto inicial de todas las páginas.
   - A partir de ahí funcionará solo cada 4 horas.

Más detalles en [`GUIA_FACIL.md`](GUIA_FACIL.md). La lista completa de URLs está en [`data/urls_registradas.csv`](data/urls_registradas.csv).
