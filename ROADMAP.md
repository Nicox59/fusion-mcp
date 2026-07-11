# Roadmap de Mapeo de Fusion MCP

Este documento define el estado actual del proyecto y el backlog para seguir ampliando el mapeo de Autodesk Fusion 360 dentro de Codex.

La idea es usar este archivo como referencia viva. Cada vez que agreguemos nuevas tools, debemos actualizar:

1. este roadmap
2. `README.md`
3. `server/main.py`
4. `fusion_addin/FusionCodexBridge/FusionCodexBridge.py`

## Objetivo

Tener Fusion 360 ampliamente mapeado a traves de MCP, con prioridad en:

1. diseno paramétrico y modelado solido
2. sketches y geometria de referencia
3. componentes y documentos
4. ergonomia para agentes
5. workspaces avanzados

## Estado actual

### Infraestructura

- [x] Bridge local Fusion -> HTTP
- [x] Servidor MCP por `stdio`
- [x] Instalador para Windows
- [x] Registro en Codex y VS Code
- [x] Tool de escape hatch con `fusion_run_script`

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
- [x] `fusion_import_step`
- [x] `fusion_create_document`
- [x] `fusion_activate_document`
- [x] `fusion_save_document`
- [x] `fusion_list_cloud_projects`
- [x] `fusion_save_document_as`
- [x] `fusion_close_document`
- [x] `fusion_export_sketch_dxf`
- [x] `fusion_import_dxf`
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
- [x] `fusion_create_plate_with_holes`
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
- [x] `fusion_rename_mesh_body`
- [x] `fusion_set_mesh_body_visibility`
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
- [x] mapeo inicial de setups y toolpaths
- [x] inspeccion y edicion generica de parametros CAM
- [x] administracion basica de setups y operaciones
- [ ] crear operaciones CAM concretas con herramientas y parametros
- [ ] maquinas, posts, NC Programs y postprocesado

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
- [x] `fusion_capture_viewport`
- [x] `fusion_start_local_render`
- [x] `fusion_list_render_jobs`
- [x] mapeo inicial de camara, capturas y render local asincrono
- [ ] helper de secuencia de frames parametrica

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

Si queremos maximizar valor rapido, el siguiente bloque deberia ser:

1. operaciones CAM concretas y bibliotecas de herramientas
2. maquinas, posts y NC Programs
3. helper parametrico para secuencias de render
4. mas operaciones por componente anidado
5. auditar nuevas versiones de la API para Simulation, Drawing, Rib y Sheet Metal

Las limitaciones que sigan sin API publica deben mantenerse visibles y no marcarse como implementadas.

## Regla para seguir avanzando

Cada vez que terminemos una tanda de tools:

1. marcar aqui lo implementado
2. agregarlo al `README`
3. reinstalar el plugin
4. probarlo contra Fusion real
