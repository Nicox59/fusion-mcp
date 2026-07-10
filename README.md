# Fusion MCP para Codex

Este proyecto contiene un plugin local para Codex y un add-in para Fusion 360. La idea es que Codex pueda inspeccionar y automatizar Autodesk Fusion 360 a traves de MCP.

## Arquitectura

- `server/main.py`: servidor MCP local que Codex inicia por `stdio`
- `fusion_addin/FusionCodexBridge/`: add-in de Fusion 360 que expone un bridge HTTP local en `127.0.0.1:19851`
- `.mcp.json`: indica a Codex como iniciar el servidor MCP local
- `.vscode/mcp.json`: configuracion opcional para que VS Code muestre el servidor MCP en su interfaz

El servidor MCP se comunica con el add-in de Fusion por HTTP. El add-in se encarga de ejecutar el trabajo en el hilo principal de Fusion usando un evento personalizado.

## Herramientas que expone el MCP

- `fusion_ping`
- `fusion_status`
- `fusion_list_documents`
- `fusion_active_design_summary`
- `fusion_list_user_parameters`
- `fusion_list_bodies`
- `fusion_list_body_topology`
- `fusion_upsert_user_parameter`
- `fusion_create_rectangle_sketch`
- `fusion_create_circle_sketch`
- `fusion_create_box`
- `fusion_create_cylinder`
- `fusion_extrude_profile`
- `fusion_create_hole`
- `fusion_fillet_edges`
- `fusion_chamfer_edges`
- `fusion_set_body_appearance`
- `fusion_create_component`
- `fusion_export_step`
- `fusion_export_stl`
- `fusion_import_step`
- `fusion_run_script`

## Requisitos

- Windows con `python` disponible en `PATH`
- Autodesk Fusion 360

## Instalacion recomendada en Windows

Si ya tienes este repositorio localmente, la forma mas rapida de instalarlo es:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install-fusion-mcp.ps1
```

Ese instalador hace lo siguiente:

- copia el plugin en `~/plugins/fusion-mcp`
- actualiza `~/.agents/plugins/marketplace.json`
- instala las dependencias de `requirements.txt`
- copia el add-in de Fusion en `%APPDATA%\Autodesk\Autodesk Fusion 360\API\AddIns\FusionCodexBridge` si esa carpeta existe; si no, usa `%APPDATA%\Autodesk\Autodesk Fusion\API\AddIns\FusionCodexBridge`

Si solo quieres instalar la parte de Codex y todavia no copiar el add-in de Fusion, puedes usar:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install-fusion-mcp.ps1 -SkipFusionAddIn
```

## Paso a paso para dejarlo funcionando

1. Abre una terminal en la raiz del repositorio.

2. Ejecuta el instalador:

   ```powershell
   powershell -ExecutionPolicy Bypass -File .\scripts\install-fusion-mcp.ps1
   ```

3. Abre Fusion 360.

4. En Fusion, entra a **Utilities > Add-Ins > Scripts and Add-Ins**.

5. Ve a la pestaña **Add-Ins**.

6. Si la lista aparece vacia, limpia los filtros antes de asumir que falta el add-in.

7. Busca `FusionCodexBridge` y ejecutalo con **Run**.

8. Si `FusionCodexBridge` no aparece en la lista, usa el boton `+` y apunta manualmente a una de estas carpetas:

   - `%APPDATA%\Autodesk\Autodesk Fusion 360\API\AddIns\FusionCodexBridge`
   - `%APPDATA%\Autodesk\Autodesk Fusion\API\AddIns\FusionCodexBridge`

9. Verifica que el bridge local de Fusion este corriendo:

   ```powershell
   Invoke-RestMethod http://127.0.0.1:19851/health
   ```

   Deberias recibir una respuesta JSON con `"ok": true`.

10. Reinicia Codex o recarga la ventana de VS Code si hace falta.

11. Si usas Codex CLI o la app de Codex, registra el servidor MCP una sola vez:

   ```powershell
   codex mcp add fusion-local -- python "$HOME\plugins\fusion-mcp\server\main.py"
   ```

12. Comprueba que el servidor quedo registrado:

   ```powershell
   codex mcp list
   ```

13. Si usas VS Code, abre este repositorio como workspace y ejecuta **MCP: List Servers**.

14. Deberias ver `fusion-local` desde `.mcp.json` y/o `fusionLocal` desde `.vscode/mcp.json`.

15. Si aparece como `Stopped`, inicalo desde la interfaz MCP de VS Code.

16. Vuelve a Codex y prueba con una instruccion simple, por ejemplo:

   - `revisa el diseño activo en Fusion`
   - `haz un fusion_status`
   - `crea una caja de 10x6x3 cm`

## Instalacion manual

Si no quieres usar el instalador, puedes hacer el proceso a mano:

1. Instala las dependencias de Python:

   ```powershell
   pip install -r requirements.txt
   ```

2. Copia `fusion_addin/FusionCodexBridge/` a una carpeta de Add-Ins de Fusion:

   - `%APPDATA%\Autodesk\Autodesk Fusion 360\API\AddIns\`
   - o `%APPDATA%\Autodesk\Autodesk Fusion\API\AddIns\`

3. Registra el servidor MCP en Codex:

   ```powershell
   codex mcp add fusion-local -- python "$PWD\server\main.py"
   ```

4. Abre Fusion 360 y ejecuta `FusionCodexBridge` desde **Utilities > Add-Ins > Scripts and Add-Ins**.

## Solucion de problemas

- Si Fusion muestra la lista de add-ins vacia, primero limpia los filtros de la ventana **Scripts and Add-Ins**.
- Si VS Code muestra `No MCP Servers found`, ejecuta **Developer: Reload Window** y luego vuelve a usar **MCP: List Servers**.
- No busques `fusion-local` en el Marketplace de extensiones de VS Code. Es un servidor MCP local, no una extension del marketplace.
- Si Codex ve el servidor pero las acciones contra Fusion fallan, verifica que `http://127.0.0.1:19851/health` responda con `"ok": true`.

## Notas

- `fusion_run_script` ejecuta Python dentro de Fusion con acceso completo a la API. Usalo solo con codigo confiable.
- La herramienta de script devuelve el valor asignado a la variable `result`.
- Si el bridge no esta corriendo, empieza probando con `fusion_ping` o `fusion_status` despues de iniciar el add-in.
