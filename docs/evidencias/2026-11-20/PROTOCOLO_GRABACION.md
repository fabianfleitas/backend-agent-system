# Protocolo de grabación — audios reales del investigador (3.2)

## Antes de grabar

1. Ambiente silencioso, sin música ni conversación de fondo.
2. Micrófono a unos **20–30 cm** de la boca (el mismo para las 8 grabaciones).
3. Habla con **voz y ritmo naturales**, como si consultaras a un asistente:
   no leas pausado ni exagerado. Si te equivocás, repetí la grabación.

## Durante la grabación

- Una grabación por frase de la lista (`r01`…`r08`).
- Guardá cada audio en la carpeta que se indica abajo con el nombre
  `r01.m4a`, `r02.m4a`, … (QuickTime → Nueva grabación de audio, o la app
  Grabación de voz del teléfono; cualquiera de los dos sirve).
- Inmediatamente después de cada grabación, escribí en `r01.txt`, `r02.txt`, …
  la **transcripción literal de lo que dijiste** (aunque hayas dicho algo
  distinto a la frase propuesta: la referencia debe reflejar el audio real).
- Anotá para cada grabación: duración (aprox.), ambiente (silencioso/ruido
  leve), distancia al micrófono y dispositivo usado — la plantilla
  `condiciones_grabacion.csv` tiene una fila por audio.

## Frases propuestas (validables; podés ajustarlas antes de grabar)

| ID | Tipo | Frase |
|---|---|---|
| r01 | Corta | ¿Cuáles son los requisitos para la matrícula de ingresantes? |
| r02 | Larga + fecha | Necesito saber hasta qué fecha puedo inscribirme en el periodo de matrícula del semestre 2026. |
| r03 | Institucional | ¿Cómo solicito la devolución de un pago duplicado en Tesorería? |
| r04 | Larga + término académico | Perdí la materia tres veces y quiero saber qué dice el reglamento académico sobre la tercera oportunidad de examen. |
| r05 | Término académico | ¿Qué becas por mérito ofrece la institución y qué promedio necesito? |
| r06 | Números y meses | Tengo dos cuotas pendientes de marzo y abril, ¿puedo pedir un plan de pagos en Tesorería? |
| r07 | Institucional | ¿El estado de mi matrícula se consulta en el campus virtual o en la Secretaría? |
| r08 | Larga + trámite | Quiero solicitar el certificado de alumno regular para una beca, ¿en qué oficina lo tramito y cuánto tarda? |

## Entrega

Colocá los archivos en:

```
backend-agent-system/eval/audios/human_2026-11-XX/
├── r01.m4a + r01.txt
├── r02.m4a + r02.txt
├── ...
└── condiciones_grabacion.csv   (completada)
```

Cuando me avises, los proceso con la misma configuración STT del run TTS
(`x-ai/grok-stt-2.0`, misma normalización) y calculo el WER individual y
global, consolidando la evidencia en las mismas carpetas.
