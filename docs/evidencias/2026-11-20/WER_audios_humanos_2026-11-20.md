# Evaluación del reconocimiento de voz — grabaciones reales (3.2 y 3.3)

## 1. Alcance

Complemento humano a la prueba TTS de 20 audios: **8 consultas representativas** grabadas por el investigador con voz y ritmo naturales (frases cortas y largas, términos académicos —matrícula, reglamento académico, becas por mérito—, nombres institucionales —Tesorería, Secretaría, campus virtual—, números y fechas —dos cuotas, marzo y abril, semestre 2026—).

## 2. Condiciones registradas (3.3)

| Variable | Dato registrado |
|---|---|
| Locutor | Investigador; una sola persona. |
| Dispositivo | Micrófono de iPhone (app Grabación de voz de iOS). |
| Ambiente | Silencioso, sin ruido de fondo relevante. |
| Distancia | Aproximadamente 20–30 cm entre la boca y el micrófono. |
| Formato | M4A (AAC), 48.000 Hz, mono. |
| Duración | 4,2 a 9,2 s por grabación; 53,1 s en total (ver hoja de resultados). |
| Idioma | Español; acento del investigador (Paraguay), ritmo natural, sin lectura pausada. |
| Referencia | Transcripción literal confirmada por el investigador antes del STT (r01–r08 .txt). |
| Modelo STT | x-ai/grok-stt-2.0 vía OpenRouter (endpoint /audio/transcriptions). |

## 3. Resultados (WER)

- Audios: **8/8** · Modelo STT: `x-ai/grok-stt-2.0` (mismo del run TTS).
- **WER macro: 0.00%** · **WER global por corpus: 0.00%**.
- Distancia de edición total: **0** sobre **113** palabras de referencia.
- **8/8 transcripciones perfectas** (WER 0,00%), incluidas las frases con números, meses y nombres de oficinas.

### Contexto de las tres pruebas de reconocimiento

| Prueba | Audios | WER macro | WER corpus | Modelo STT |
|---|---|---|---|---|
| TTS 08-11 (previo) | 6 | 1,52% | 1,75% | x-ai/grok-stt-1.0 |
| TTS 20-11 (20 audios) | 20 | 1,08% | 1,08% | x-ai/grok-stt-2.0 |
| **Reales 20-11** | **8** | **0.00%** | **0.00%** | x-ai/grok-stt-2.0 |

## 4. Archivos conservados

- `eval/audios/human_2026-11-20/`: 8 audios renombrados descriptivamente (r01–r08, tema de la consulta) + 8 referencias literales `.txt`.
- `audios_humanos/` en ambas carpetas de evidencia: copia de los 8 audios y de las 8 referencias.
- Reporte JSON: `wer_20261120_162440_095221.json` · Hoja: `wer_humanos_resultados.csv`.

## 5. Limitaciones

- Una sola persona locutora (el investigador): el resultado no caracteriza el desempeño ante otros acentos, edades o condiciones de habla.
- Ambiente silencioso y micrófono cercano: no mide robustez ante ruido ni lejanía; es la condición favorable, declarada en el registro 3.3.
- Frases declarativas y legibles: el habla espontánea real puede presentar muletillas, pausas y autocorrecciones ausentes aquí.
- El modelo STT cambió respecto de la corrida previa (grok-stt-1.0 retirado del proveedor); documentado en la evidencia del run TTS de 20 audios.
