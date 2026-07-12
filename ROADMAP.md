# Roadmap de Mapeo de Fusion MCP

Este documento define el estado actual del proyecto y el backlog para seguir ampliando el mapeo de Autodesk Fusion 360 dentro de Codex.

La idea es usar este archivo como referencia viva. Cada vez que agreguemos nuevas tools, debemos actualizar:

1. este roadmap
2. `README.md`
3. `server/main.py`
4. `fusion_addin/FusionCodexBridge/FusionCodexBridge.py`

## Objetivo

Tener Fusion 360 ampliamente mapeado a traves de MCP, con prioridad en:

1. seguridad y confiabilidad para uso local
2. diseno parametrico y modelado solido
3. sketches y geometria de referencia
4. componentes, ensamblajes y documentos
5. ergonomia para agentes
6. workspaces avanzados

La meta realista es cubrir de forma segura y comprobada toda la API publica de Fusion. No se considera posible alcanzar paridad absoluta con la interfaz mientras Autodesk mantenga funciones sin API publica.

## Estado actual

### Infraestructura

- [x] Bridge local Fusion -> HTTP
- [x] Servidor MCP por `stdio`
- [x] Instalador para Windows
- [x] Registro en Codex y VS Code
- [x] Tool de escape hatch con `fusion_run_script`

### Estado de producto

- [x] 166 tools MCP unicas
- [x] Bridge fuente version `0.8.8`
- [x] Instalacion automatica del servidor y add-in
- [x] Recargar `FusionCodexBridge` y confirmar `0.8.8` en `/health`
- [ ] Ejecutar smoke tests reales de todas las familias de tools en Fusion
- [ ] Alcanzar criterios de produccion definidos al final de este documento

### Seguridad y confiabilidad

- [x] Generar un token aleatorio por PC desde el instalador
- [x] Guardar credenciales fuera del repositorio con permisos solo para el usuario
- [x] Enviar el token desde MCP y validarlo en cada request del bridge
- [x] Rechazar requests sin token o con token incorrecto
- [ ] Hacer `fusion_run_script` opt-in y desactivarlo por defecto
- [ ] Agregar limite de tamano para payloads HTTP
- [ ] Restringir o confirmar rutas de lectura y escritura fuera del workspace
- [ ] Registrar auditoria de operaciones destructivas sin guardar secretos
- [ ] Definir permisos `read`, `write`, `delete`, `filesystem`, `cam_post` y `script`

La autenticacion debe ser transparente: en una instalacion existente solo se vuelve a ejecutar `install-fusion-mcp.ps1`, se reinicia Codex y se recarga el add-in.

### Versionado y compatibilidad

- [x] Sincronizar version en bridge, manifiesto del add-in y `plugin.json`
- [x] Agregar version de protocolo al endpoint `/health`
- [x] Impedir que MCP use un bridge incompatible y entregar un error guiado
- [x] Activar el add-in al inicio mediante `runOnStartup=true`
- [ ] Detectar version de Fusion, Python embebido y capacidades preview
- [ ] Agregar changelog y proceso de release
- [ ] Agregar instalacion, actualizacion y desinstalacion idempotentes
- [ ] Cambiar la copia del instalador para eliminar archivos obsoletos de versiones anteriores

### Pruebas y calidad

- [ ] Crear tests unitarios para validadores, selectores y serializadores
- [ ] Crear un bridge simulado para probar las 166 tools sin abrir Fusion
- [x] Crear primeros tests de contrato para autenticacion y wrappers MCP nuevas
- [x] Crear test de metadata para sincronizar README, ROADMAP, versiones y protocolo
- [x] Ejecutar smoke test real de `fusion_import_svg`, apariencia de mesh y viewport sobre Fusion `0.8.x`
- [x] Ejecutar smoke test real de `fusion_printability_report` con caso no imprimible y solido imprimible
- [x] Ejecutar smoke test real de `fusion_create_printable_svg_plate` con SVG simple y reporte imprimible
- [x] Ejecutar smoke test real de `fusion_list_sketch_profiles` con SVG simple
- [x] Ejecutar smoke test real de seleccion automatica `largest` con SVG de dos perfiles
- [x] Ejecutar smoke test real de `fusion_export_printable_stl` con placa SVG y archivo STL
- [x] Crear primer smoke test scriptable contra documento desechable: `scripts/smoke_printable_svg.py`
- [ ] Crear tests de contrato MCP -> HTTP -> respuesta
- [ ] Ampliar smoke tests contra documentos desechables para Design, Assembly, Sheet Metal, Mesh, CAM y Drawing
- [ ] Crear fixtures para Design, Assembly, Sheet Metal, Mesh, CAM y Drawing
- [ ] Probar errores, indices invalidos, documentos vacios y operaciones parciales
- [ ] Agregar CI con compilacion, lint, type-check, rutas, schemas y documentacion
- [ ] Mantener una matriz de compatibilidad por version de Fusion
- [ ] No marcar una tool como completa hasta probarla dentro de Fusion real

### Transacciones y trabajos largos

- [ ] Agrupar operaciones compuestas en una sola accion de Undo
- [ ] Implementar rollback cuando una operacion compuesta falla
- [ ] Agregar `dry_run` para operaciones destructivas cuando sea viable
- [ ] Agregar confirmacion para borrar, cerrar sin guardar y postprocesar CNC
- [ ] Asignar IDs persistentes a toolpaths, renders, animaciones y exports largos
- [ ] Consultar progreso, resultado y error de trabajos asincronos
- [ ] Permitir cancelacion real despues de un timeout
- [ ] Evitar que una operacion siga modificando Fusion despues de que MCP informe timeout
- [ ] Definir comportamiento seguro ante requests concurrentes

### Arquitectura y mantenibilidad

- [ ] Dividir `server/main.py` por dominios
- [ ] Dividir `FusionCodexBridge.py` por dominios
- [ ] Reemplazar la cadena de rutas por un registro declarativo de endpoints
- [ ] Definir schemas compartidos para requests y responses
- [ ] Generar automaticamente tools, rutas y lista del README desde un registro comun
- [ ] Agregar respuestas estandarizadas con `ok`, `data`, `warnings`, `job` y `error`
- [ ] Mantener compatibilidad hacia atras o documentar migraciones
- [ ] Agregar logs estructurados y diagnostico descargable

### Contexto e inspeccion

- [x] `fusion_ping`
- [x] `fusion_status`
- [x] `fusion_list_documents`
- [x] `fusion_active_design_summary`
- [x] `fusion_list_user_parameters`
- [x] `fusion_list_all_parameters`
- [x] `fusion_list_bodies`
- [x] `fusion_list_sketches`
- [x] `fusion_list_sketch_curves`
- [x] `fusion_list_sketch_profiles`
- [x] `fusion_list_components`
- [x] `fusion_list_construction_planes`
- [x] `fusion_list_construction_geometry`
- [x] `fusion_list_available_appearances`
- [x] `fusion_list_body_topology`
- [x] `fusion_find_entities`

### Parametros

- [x] `fusion_upsert_user_parameter`
- [x] `fusion_delete_user_parameter`
- [x] listar parametros de modelo, no solo user parameters
- [x] borrar parametros

### Sketches

- [x] `fusion_create_rectangle_sketch`
- [x] `fusion_create_circle_sketch`
- [x] `fusion_create_line_sketch`
- [x] `fusion_create_arc_sketch`
- [x] `fusion_create_polyline_sketch`
- [x] `fusion_create_polygon_sketch`
- [x] `fusion_create_slot_sketch`
- [x] `fusion_offset_sketch_curves`
- [x] `fusion_add_sketch_constraint`
- [x] `fusion_add_sketch_dimension`
- [x] `fusion_inspect_sketch`
- [x] `fusion_rename_sketch`
- [x] `fusion_set_sketch_visibility`
- [x] `fusion_delete_sketch`
- [x] crear lineas
- [x] crear arcos
- [x] crear polilineas
- [x] crear poligonos
- [x] crear slots
- [x] offset de curvas
- [x] constraints geometricas basicas
- [x] cotas de sketch basicas
- [x] listar entidades dentro de un sketch
- [x] seleccionar sketch por nombre mediante `fusion_find_entities`

### Geometria de referencia

- [x] `fusion_create_offset_construction_plane`
- [x] `fusion_create_midplane`
- [x] `fusion_create_angled_construction_plane`
- [x] `fusion_create_construction_point_from_sketch_point`
- [x] `fusion_create_construction_axis_by_two_points`
- [x] `fusion_create_construction_plane_by_three_points`
- [x] `fusion_rename_construction_entity`
- [x] `fusion_delete_construction_entity`
- [x] `fusion_rename_construction_plane`
- [x] `fusion_delete_construction_plane`
- [x] crear planos por tres puntos
- [x] crear planos por angulo
- [x] crear planos medios
- [x] crear ejes de construccion
- [x] crear puntos de construccion
- [x] listar ejes y puntos de construccion

### Modelado solido basico

- [x] `fusion_revolve_profile`
- [x] `fusion_create_box`
- [x] `fusion_create_cylinder`
- [x] `fusion_extrude_profile`
- [x] `fusion_create_hole`
- [x] `fusion_fillet_edges`
- [x] `fusion_chamfer_edges`
- [x] `fusion_combine_bodies`
- [x] `fusion_shell_body`
- [x] `fusion_mirror_bodies`
- [x] `fusion_rectangular_pattern_bodies`
- [x] `fusion_circular_pattern_bodies`
- [x] `fusion_translate_bodies`
- [x] `fusion_rotate_bodies`
- [x] `fusion_delete_body`
- [x] `fusion_rename_body`
- [x] `fusion_set_body_visibility`
- [x] `fusion_set_body_appearance`
- [x] `fusion_sweep_profile`
- [x] `fusion_loft_profiles`
- [x] `fusion_scale_bodies`
- [x] `fusion_split_body`
- [x] `fusion_draft_faces`
- [x] `fusion_thread_faces`
- [x] `fusion_replace_faces`
- [x] `fusion_thicken_faces`
- [x] thread
- [ ] ribs/webs: la API publica `RibFeatures` es de solo lectura
- [x] reemplazar caras
- [x] thicken

### Componentes y estructura

- [x] `fusion_create_component`
- [x] `fusion_list_component_entities`
- [x] `fusion_rename_component`
- [x] `fusion_delete_component`
- [x] `fusion_set_component_visibility`
- [x] `fusion_activate_component`
- [x] `fusion_translate_component`
- [x] `fusion_create_box_in_component`
- [x] `fusion_create_cylinder_in_component`
- [x] `fusion_extrude_component_profile`
- [x] `fusion_list_assembly_tree`
- [x] `fusion_list_occurrence_entities`
- [x] `fusion_create_nested_component`
- [x] `fusion_move_occurrence_to_component`
- [x] `fusion_translate_occurrence`
- [x] renombrar componentes
- [x] borrar componentes
- [x] mostrar/ocultar componentes
- [x] mover componentes por traslacion
- [x] activar componente
- [x] listar bodies y sketches por componente
- [x] operaciones basicas dentro de componentes no raiz
- [x] soporte de ensamblajes mas profundo mediante `fullPathName`

### Documentos y archivos

- [x] `fusion_export_step`
- [x] `fusion_export_stl`
- [x] `fusion_export_printable_stl`
- [x] `fusion_import_step`
- [x] `fusion_create_document`
- [x] `fusion_activate_document`
- [x] `fusion_save_document`
- [x] `fusion_list_cloud_projects`
- [x] `fusion_save_document_as`
- [x] `fusion_close_document`
- [x] `fusion_export_sketch_dxf`
- [x] `fusion_import_dxf`
- [x] `fusion_import_svg`
- [x] `fusion_export_cad`
- [x] `fusion_import_cad`
- [x] crear documento nuevo
- [x] guardar documento previamente guardado
- [x] guardar como en una carpeta existente de Fusion Team
- [x] activar documento por indice
- [x] cerrar documento
- [x] importar/exportar DXF
- [x] importar/exportar IGES/SAT/SMT

### Ergonomia para agentes

- [x] indices para acceder a bodies, sketches y planos
- [x] acceso por nombre mediante resolucion a indices
- [x] busqueda fuzzy
- [x] `fusion_resolve_entity_token`
- [x] `fusion_reload_bridge`
- [x] `fusion_create_plate_with_holes`
- [x] `fusion_create_printable_svg_plate`
- [x] primer helper de alto nivel
- [x] mensajes de error mas guiados
- [x] operaciones compuestas tipo "placa con agujeros"
- [x] descubrimiento y resolucion mediante `entityToken`

### Feature/timeline awareness

- [x] `fusion_list_timeline`
- [x] `fusion_rename_timeline_object`
- [x] `fusion_set_timeline_suppression`
- [x] `fusion_delete_timeline_object`
- [x] `fusion_inspect_timeline_dependencies`
- [x] listar features del timeline
- [x] renombrar features
- [x] suprimir/reactivar features
- [x] borrar features
- [x] inspeccionar dependencias basicas

### Workspaces avanzados

#### Surface

- [x] `fusion_list_surface_bodies`
- [x] `fusion_patch_profile`
- [x] `fusion_stitch_surface_bodies`
- [x] `fusion_unstitch_faces`
- [x] `fusion_extend_surface_edges`
- [x] `fusion_create_ruled_surface`
- [x] `fusion_untrim_surface_faces`
- [x] `fusion_trim_surfaces`
- [x] mapeo inicial
- [x] extend, trim, untrim y ruled surface

#### Mesh

- [x] `fusion_list_mesh_bodies`
- [x] `fusion_printability_report`
- [x] `fusion_rename_mesh_body`
- [x] `fusion_set_mesh_body_visibility`
- [x] `fusion_set_mesh_body_appearance`
- [x] `fusion_delete_mesh_body`
- [x] `fusion_import_mesh`
- [x] `fusion_convert_mesh_to_brep` (API preview)
- [x] `fusion_reduce_mesh` (API preview)
- [x] `fusion_repair_mesh` (API preview)
- [x] `fusion_combine_mesh_bodies` (API preview)
- [x] mapeo inicial
- [x] importar, convertir, reducir, reparar y combinar meshes

#### Sheet Metal

- [x] `fusion_list_sheet_metal_rules`
- [x] `fusion_create_sheet_metal_rule`
- [x] `fusion_activate_sheet_metal_rule`
- [x] `fusion_create_open_hem`
- [x] `fusion_create_sheet_metal_rip`
- [x] mapeo inicial
- [ ] base flange/flange no disponible para creacion en la API publica

#### Manufacture

- [x] `fusion_activate_manufacture_workspace`
- [x] `fusion_manufacture_status`
- [x] `fusion_list_cam_setups`
- [x] `fusion_create_milling_setup`
- [x] `fusion_list_cam_strategies`
- [x] `fusion_generate_toolpaths`
- [x] `fusion_list_cam_parameters`
- [x] `fusion_set_cam_parameter`
- [x] `fusion_rename_cam_setup`
- [x] `fusion_delete_cam_setup`
- [x] `fusion_rename_cam_operation`
- [x] `fusion_set_cam_operation_suppression`
- [x] `fusion_delete_cam_operation`
- [x] `fusion_list_document_cam_tools`
- [x] `fusion_list_cam_tool_library`
- [x] `fusion_create_cam_operation`
- [x] `fusion_list_cam_post_processors`
- [x] `fusion_list_nc_programs`
- [x] `fusion_create_nc_program`
- [x] `fusion_postprocess_nc_program`
- [x] `fusion_list_cam_machines`
- [x] `fusion_assign_cam_machine`
- [x] mapeo inicial de setups y toolpaths
- [x] inspeccion y edicion generica de parametros CAM
- [x] administracion basica de setups y operaciones
- [x] crear operaciones CAM concretas con herramientas y parametros
- [x] maquinas, posts, NC Programs y postprocesado

#### Drawing

- [x] `fusion_drawing_status`
- [x] `fusion_export_drawing_pdf`
- [x] mapeo inicial de inspeccion y exportacion PDF
- [ ] crear/editar hojas, vistas y anotaciones: no disponible de forma completa en la API publica

#### Simulation

- [x] descubrimiento y activacion generica mediante `fusion_list_workspaces` y `fusion_activate_workspace`
- [ ] crear, resolver e inspeccionar estudios: Fusion no publica un modelo de Simulation API equivalente a CAM

#### Render / Animation

- [x] `fusion_viewport_status`
- [x] `fusion_set_camera`
- [x] `fusion_set_viewport_visual_style`
- [x] `fusion_toggle_mesh_face_groups`
- [x] `fusion_capture_viewport`
- [x] `fusion_start_local_render`
- [x] `fusion_list_render_jobs`
- [x] `fusion_capture_parameter_animation`
- [x] mapeo inicial de camara, capturas y render local asincrono
- [x] helper de secuencia de frames parametrica

## Resumen realista del alcance

Hoy el proyecto cubre una base amplia de Design/Solid, Sketch, Construction, ensamblajes, documentos cloud, Surface, Mesh y Sheet Metal, ademas de bloques iniciales de Manufacture, Drawing y Render.

Todavia no es un "Fusion completo mapeado". Para acercarnos a eso, lo mas razonable es avanzar por fases:

1. cerrar bien Design / Solid
2. ampliar Sketch + Construction
3. mejorar Components + Documents
4. agregar ergonomia para agentes
5. abrir workspaces avanzados

## Prioridad recomendada

### Fase 1: cerrar Design / Solid

- [x] `revolve`
- [x] `sweep`
- [x] `loft`
- [x] patron circular
- [x] mover/rotar cuerpos
- [x] escalar cuerpos
- [x] split body
- [x] draft

### Fase 2: cerrar Sketch + Construction

- [x] lineas, arcos y polilineas
- [x] cotas y constraints basicas
- [x] planos medios y por angulo
- [x] ejes y puntos de construccion

### Fase 3: Components + Documents

- [x] operaciones basicas por componente
- [x] guardar/activar/cerrar documentos existentes
- [x] renombrar y borrar componentes
- [x] ensamblajes anidados por `fullPathName`
- [x] Save As en Fusion Team

### Fase 4: Ergonomia para Codex

- [x] seleccion por nombre
- [x] busqueda fuzzy
- [x] primer helper compuesto
- [x] mejores errores y mas contexto

### Fase 5: Workspaces avanzados

- [x] Surface basico
- [x] Mesh basico
- [x] Sheet Metal basico
- [x] Manufacture basico
- [x] Drawing basico
- [x] Render / Animation basico
- [ ] Simulation, bloqueado por alcance de API publica

## Siguiente bloque sugerido

El siguiente bloque debe priorizar seguridad y confiabilidad antes de aumentar la cantidad de tools:

1. autenticacion automatica con token local
2. sincronizacion de versiones y handshake de protocolo
3. tests unitarios y bridge simulado
4. smoke tests contra Fusion real
5. transacciones, rollback y seguimiento de trabajos largos

Despues de completar P0, continuar con la cobertura funcional siguiente.

## Cobertura funcional faltante

### Sketch avanzado

- [ ] splines, elipses, conicas y texto
- [ ] project, intersect y project-to-surface
- [ ] trim, extend, fillet y chamfer de curvas
- [ ] mirror, pattern, move y copy de entidades
- [ ] constraints coincident, midpoint, symmetry, fix, smooth y curvature
- [ ] cotas horizontales, verticales, angulares y entre puntos/curvas
- [ ] editar y borrar constraints y cotas individualmente

### Design y modelado

- [ ] boundary fill y seleccion de celdas
- [ ] split face y silhouette split
- [ ] delete face, surface delete face y merge faces
- [ ] emboss y derive
- [ ] copy/paste y cut/paste bodies
- [ ] editar inputs de features existentes de forma dedicada
- [ ] materiales fisicos y apariencias por cara
- [ ] Plastic, Boss y Snap Fit donde la API publica lo permita
- [ ] Form/T-Spline y volumetric donde la API publica lo permita
- [ ] configuraciones: tablas, filas, columnas, temas y activacion

### Ensamblajes

- [ ] joints y joint origins
- [ ] as-built joints
- [ ] rigid groups y grounding
- [ ] limites de movimiento y motion links
- [ ] contactos y contact sets
- [ ] analisis de interferencias
- [ ] componentes externos, insert, replace y break link
- [ ] soportar design intent `part`, `assembly` e `hybrid`
- [ ] nuevas assembly constraints cuando la API deje de ser preview

### Inspeccion e ingenieria

- [ ] medicion entre puntos, caras, ejes y cuerpos
- [ ] masa, densidad, centro de gravedad e inercias
- [ ] area, perimetro y centroides de perfiles
- [ ] curvature, draft y thickness analysis donde exista API
- [ ] secciones y named views
- [ ] PMI, tolerancias y anotaciones 3D donde exista API

### Arte, logos e impresion 3D

- [x] helper compuesto inicial para placa con SVG imprimible: dimensiones de placa + altura de relieve/corte + modo single-material basico
- [x] inspeccionar perfiles extruibles de SVG/sketch con areas, bounding boxes y loops para elegir `profile_indices`
- [x] seleccion automatica inicial de perfiles SVG por modo (`all`, `largest`, `area_desc`, `outer_only`) y area minima
- [ ] extender helper de placa con logo imprimible a imagen raster y modo multi-material
- [ ] importar/calcar imagenes como referencia, canvas/decal o geometria, eligiendo automaticamente entre SVG, mesh y B-Rep segun el objetivo final
- [ ] convertir calcos de imagen en cuerpos solidos imprimibles, no solo superficies o mallas abiertas de visualizacion
- [x] primer reporte basico de imprimibilidad: cuerpos cerrados/manifold y volumen no cero
- [x] exportar STL guiado por checks basicos de imprimibilidad
- [ ] validar imprimibilidad antes de terminar: escala, unidades, altura minima de relieve, grosor minimo de trazos e islas desconectadas
- [ ] generar variantes para slicer: relieve positivo, grabado negativo, stencil/corte pasante y multi-material por color
- [ ] preparar exportacion STL/3MF con cuerpos nombrados por color/material, unidades correctas y orientacion sobre la cama
- [x] avisar cuando una imagen/modelo es solo visual y no imprimible por malla abierta o volumen cero
- [ ] proponer conversion a solido o textura/decal segun el uso

### Documentos y Fusion Team

- [ ] exportar F3D, OBJ, 3MF, USD y flat-pattern DXF
- [ ] importar Fusion Archive y formatos adicionales soportados
- [ ] listar, abrir, copiar, mover y borrar DataFiles
- [ ] crear y administrar carpetas cloud
- [ ] versiones, milestones y descripciones
- [ ] referencias externas, update y advance-to-latest
- [ ] configuraciones de archivos y library items

### Surface, Mesh y Sheet Metal

- [ ] offset surface y operaciones de superficie adicionales
- [ ] remesh, separate, remove, reverse normals y face groups
- [ ] exportacion mesh con calidad y unidades configurables
- [ ] flat pattern, unfold/refold y exportacion DXF
- [ ] bends, corner closure y gestion avanzada de reglas
- [ ] base flange/flange cuando Autodesk publique creacion por API

### Manufacture avanzado

- [ ] setups dedicados para turning, jet y additive
- [ ] seleccion geometrica CAM: contours, pockets, holes, avoid y fixtures
- [ ] reconocimiento de agujeros, pockets y engravings
- [ ] templates CAM, folders y patterns
- [ ] setup sheets y simulacion de toolpaths donde exista API
- [ ] crear y editar tools, holders y presets
- [ ] manufacturing models y arrange
- [ ] operaciones inspection y probing
- [ ] administrar parametros de posts y NC Programs existentes
- [ ] seguimiento y cancelacion de toolpaths y postprocesado

### Drawing, Render y Electronics

- [ ] ampliar exportaciones de Drawing si Autodesk agrega formatos publicos
- [ ] crear/editar sheets, views, dimensions y annotations cuando exista API
- [ ] scene settings, environments, lights y render configuration
- [ ] cancelar y persistir jobs de render
- [ ] mapear Electronics: documentos, componentes, exportaciones y propiedades

### Limites de la API publica

- [ ] Simulation: crear, resolver e inspeccionar estudios
- [ ] Drawing: edicion completa de hojas, vistas y anotaciones
- [ ] Rib/Web: creacion de features
- [ ] Sheet Metal: creacion completa de base flange/flange

Estas tareas permanecen abiertas y bloqueadas hasta que Autodesk publique APIs estables. Deben revisarse en cada release de Fusion, pero no implementarse mediante automatizacion fragil de la interfaz.

## Criterios de herramienta completa

El proyecto puede considerarse una herramienta completa para la API publica cuando:

- [x] todas las requests requieren autenticacion local
- [ ] `fusion_run_script` esta aislado y desactivado por defecto
- [ ] manifiestos, servidor y bridge comparten version y protocolo
- [ ] todas las tools tienen tests de contrato
- [ ] las operaciones criticas tienen pruebas reales en Fusion
- [ ] las operaciones compuestas tienen Undo o rollback
- [ ] los trabajos largos tienen progreso, resultado y cancelacion
- [ ] la documentacion se genera desde el mismo registro que las tools
- [ ] las familias publicas prioritarias de Design, Assembly, CAM y Files estan mapeadas
- [ ] los limites sin API estan documentados y se degradan de forma guiada
- [ ] instalacion, actualizacion y desinstalacion son reproducibles
- [ ] existe un proceso de release y una matriz de compatibilidad

## Regla para seguir avanzando

Cada vez que terminemos una tanda de tools:

1. marcar aqui lo implementado
2. agregarlo al `README`
3. reinstalar el plugin
4. probarlo contra Fusion real
5. agregar o actualizar tests
6. verificar seguridad, version y compatibilidad
