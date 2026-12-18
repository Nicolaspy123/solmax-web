# Solmax

Recordatorios de pedidos a proveedores y libreta de pedidos, con envío por WhatsApp.
Solo necesita **Python** para andar en la PC: no hay que instalar nada más.

## Cómo iniciarla

En VS Code apretá **F5** y elegí "Iniciar Solmax". También podés usar la terminal:

```
python server.py
```

Abrí http://localhost:8000. La clave para entrar aparece en la terminal y en `datos/config.json`.

## Qué tiene

- **Hoy:** lo que toca hacer en el día, con "Armar pedido" y "Hecho".
- **Recordatorios:** proveedor y días de la semana en que se repite.
- **Pedidos:** se escriben por producto o "todo junto" en texto libre (cada equipo recuerda la forma elegida); por producto, con cantidad en unidades, packs, cajas o bultos (con cuántas trae cada uno), historial, estados (pendiente, enviado, recibido) y búsqueda.
- **Configuración:** número del dueño, envío automático por Bird y estado de cada parte.
- **WhatsApp:**
  - botón verde que abre WhatsApp con el pedido escrito;
  - envío automático por Bird (WhatsApp Business) al guardar un pedido.
- Se actualiza sola cada 30 segundos, así que podés usarla desde la PC y el celular a la vez.

## Publicada en internet (Render + Neon)

- **Base de datos:** PostgreSQL en [Neon](https://neon.tech). El servidor la usa cuando existe la variable `DATABASE_URL`.
  Sin esa variable, como en tu PC, usa SQLite (`datos/solmax.db`).
- **Web:** [Render](https://render.com), configurada con `render.yaml`. Tiene HTTPS automático.

Variables de entorno en Render:

| Variable | Para qué |
|---|---|
| `DATABASE_URL` | La cadena de conexión de Neon (`postgresql://...`) |
| `APP_CLAVE` | La clave para entrar. Render la genera; la ves en *Environment*. |
| `SECRETO` | Firma las sesiones. Render la genera. |
| `BIRD_API_KEY` | Clave de la API de Bird (`bk_us1_...`) con permiso `whatsapp:write`. Sin ella, el envío automático queda apagado. |

**Para actualizar la web:** hacé los cambios, y después en la terminal:

```
git add -A
git commit -m "Describí el cambio"
git push
```

Render la vuelve a publicar sola en 1 o 2 minutos.

El plan gratis de Render "se duerme" después de 15 minutos sin visitas, y la primera carga tarda cerca de un minuto.
Para que responda siempre al instante conviene el plan Starter (US$7/mes): se cambia en Render, sin tocar el código.

## Envío automático (Bird)

- La plantilla `pedido_nuevo` (en español) usa los datos `proveedor`, `fecha`, `productos` y `nota`.
- La clave de Bird queda solo en el servidor: nunca llega al navegador.
- Si el envío falla, el pedido queda marcado "auto falló" y se puede mandar a mano con el botón verde.
