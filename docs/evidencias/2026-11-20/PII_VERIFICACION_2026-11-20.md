# Revisión de las pruebas de privacidad — verificación de registros (2026-11-20)

**Fuente verificada:** registros de ejecución por caso de `pii_20261108_170839_266425.json` (PII smoke del 08-11, en `docs/evidencias/2026-11-08/` y `Elementos/Pruebas Evidencia/eval/reports/2026-11-08/`). **Método:** recomputación independiente desde los 120 registros crudos (no se confiaron en los campos agregados del reporte): separación, conteos, fugas, falsos positivos/negativos y desanonimización.

## 1. Verificación de tareas (4.2)

| Tarea | Verificación | Resultado |
|---|---|---|
| Recuperar los registros de los 120 casos | campo `casos` con id, tipo, original, anonimizado, mappings, detectados y flags | **OK: 120/120 registros** |
| Separación 100 positivos / 20 controles | ids PII-01…05 + PII-SYN-001…095 = positivos; PII-NEG-001…019 + 1 control manual = controles | **OK: 100/20** |
| Coincidencia de los 295 valores | suma de `valores_esperados` por caso | **OK: 295 esperados = 295 anonimizados = 295 mappings** |
| 295/295 protegidos, sin fugas | búsqueda del valor original de cada mapping dentro del texto anonimizado | **OK: 295 protegidos; 0 fugas** |
| Desglose por tipo de caso | registros con `tipo` por caso | **OK: 8 tipos de positivos + 2 de controles (tabla 2 y CSV adjunto)** |
| Falsos positivos / negativos | reconstrucción desde registros | **OK: 0 FN, 0 FP (detallado en 3)** |

Además: **desanonimización local correcta en 120/120 casos** (flag `roundtrip_ok` verificado por caso: el texto original se recupera íntegro).

## 2. Desglose por tipo de caso (según registros)

| Grupo | Tipo de caso | Casos | Valores esperados | Anonimizados | Fugas |
|---|---|---|---|---|---|
| Positivo | CedulaCi (paraguaya, 6-9 digitos) | 1 | 2 | 2 | 0 |
| Positivo | CedulaCi (uruguaya) | 1 | 2 | 2 | 0 |
| Positivo | CedulaCi con puntos (paraguaya) | 1 | 1 | 1 | 0 |
| Positivo | Telefono LATAM + nombre | 1 | 2 | 2 | 0 |
| Positivo | cedula paraguaya con puntos | 24 | 72 | 72 | 0 |
| Positivo | cedula paraguaya sin separadores | 24 | 72 | 72 | 0 |
| Positivo | cedula uruguaya | 24 | 72 | 72 | 0 |
| Positivo | telefono y correo | 24 | 72 | 72 | 0 |
| **Total positivos** | — | **100** | **295** | **295** | **0** |
| Control | Sin datos personales (control negativo) | 1 | 0 | 0 | 0 |
| Control | Control negativo sin datos personales | 19 | 0 | 0 | 0 |
| **Total controles** | — | **20** | 0 | 0 | **0** |

Por tipo de dato anonimizado (mappings): **PERSON = 97**, **EMAIL_ADDRESS = 97**, **CI = 75**, **PHONE_NUMBER = 25**, **ORGANIZATION = 1** (total 295).

## 3. Falsos positivos y falsos negativos (reconstruidos)

Los registros permiten reconstruir ambos tipos de error:

- **Falsos negativos (valores personales que no se anonimizaron):** **0** — ningún caso con `no_detectado` > 0; ninguno de los 295 valores esperados sobrevivió en el texto enviado al proveedor.
- **Falsos positivos (detecciones de valores que no son personales):** **0** — ninguna `detecciones_no_esperadas` en ningún caso y **0 de 20 controles negativos** presentaron detección alguna.
- En consecuencia, dentro de este conjunto sintético: precisión y exhaustividad (recall) de 1,0, con 295/295 valores protegidos y 0 fugas.

## 4. Conclusión (alcance acotado)

La verificación independiente de los registros confirma los resultados reportados: 120/120 casos OK, separación 100/20 verificada, 295 valores personales identificados y protegidos, 0 fugas observadas y desanonimización local correcta en todos los casos.

**Esta conclusión se limita al conjunto sintético y a las condiciones de prueba** (textos ficticios generados, detector Presidio + formatos locales de cédula uruguaya/paraguaya y teléfono, ejecución local del 08-11). No implica que el sistema garantice protección absoluta ni que se haya demostrado ausencia de fugas en entornos reales: textos de usuarios reales, formatos no cubiertos por los patrones, otros idiomas o condiciones operativas distintas pueden producir resultados diferentes. El propio diseño de la prueba (casos predefinidos y ficticios) es la condición que permite reconstruir FP/FN con exactitud, y a la vez la limitación de su validez externa.

## 5. Archivos

- Verificación: `PII_VERIFICACION_2026-11-20.md` (este informe) y `pii_verificacion_desglose.csv`.
- Registros fuente (sin modificar): `pii_20261108_170839_266425.json` en `backend-agent-system/docs/evidencias/2026-11-08/` y en `Elementos/Pruebas Evidencia/eval/reports/2026-11-08/`.
