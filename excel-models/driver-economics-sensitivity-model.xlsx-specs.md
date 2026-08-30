# Especificaciones: Modelo de Sensibilidad Financiera (Unit Economics)

## Objetivo
Simular el impacto en el margen neto del conductor frente a variaciones en la comisión de la plataforma (Take-Rate) y diferentes estrategias de horas de trabajo (Pico vs Valle).

## 1. Estructura de Pestañas
- **`Dashboard`**: Resumen ejecutivo, gráficas de sensibilidad y KPIs de Unit Economics.
- **`Supuestos (Assumptions)`**: Inputs dinámicos y parámetros de costo (variables y fijos).
- **`Sensibilidad (Data Table)`**: Tabla de datos cruzada de doble entrada.

## 2. Hoja `Supuestos` (Inputs Variables)

Crea una tabla con formato y nombra los rangos (Named Ranges) para facilitar la lectura de fórmulas:

| Categoría | Parámetro | Valor (Input) | Nombre de Rango |
| :--- | :--- | :--- | :--- |
| **Ingresos** | Tarifa Base Promedio/Viaje | `$18.50` | `rng_AvgFare` |
| **Ingresos** | Propina Promedio/Viaje | `$3.50` | `rng_AvgTip` |
| **Ingresos** | Viajes Promedio / Hora | `2.5` | `rng_TripsPerHour` |
| **Costos Variables** | Costo Combustible / Milla | `$0.18` | `rng_FuelPerMile` |
| **Costos Variables** | Mantenimiento / Milla | `$0.07` | `rng_MaintPerMile` |
| **Costos Variables** | Millas Promedio / Viaje | `4.2` | `rng_MilesPerTrip` |
| **Costos Fijos** | Seguro Anual Comercial | `$6,000` | `rng_Insurance` |
| **Costos Fijos** | Depreciación Vehículo Anual | `$4,500` | `rng_Depreciation` |
| **Plataforma** | Comisión de Plataforma (Take-Rate) | `25%` | `rng_TakeRate` |
| **Comportamiento**| Horas Trabajadas / Semana | `40` | `rng_HoursPerWeek` |

## 3. Hoja `Dashboard` (Cálculos de Unit Economics)

Utiliza estas fórmulas analíticas haciendo referencia a los rangos nombrados:

- **Ingreso Bruto / Hora**: `=(rng_AvgFare + rng_AvgTip) * rng_TripsPerHour`
- **Comisión de Plataforma / Hora**: `=rng_AvgFare * rng_TakeRate * rng_TripsPerHour` *(Asumiendo que no hay comisión sobre propinas)*
- **Costo Operativo / Hora**: `=(rng_FuelPerMile + rng_MaintPerMile) * rng_MilesPerTrip * rng_TripsPerHour`
- **Costo Fijo / Hora**: `=ROUND((rng_Insurance + rng_Depreciation) / (52 * rng_HoursPerWeek), 2)`
- **Ingreso Neto del Conductor / Hora**: `=[Ingreso Bruto / Hora] - [Comisión Plataforma / Hora] - [Costo Operativo / Hora] - [Costo Fijo / Hora]`

*(Formatear la celda de Ingreso Neto en verde oscuro con tipografía clara).*

## 4. Matriz de Sensibilidad de Doble Entrada (Data Table)

Crea una tabla de análisis de sensibilidad (Data > What-If Analysis > Data Table).

- **Fila superior (Row Input)**: Horas trabajadas por semana (ej. 20, 30, 40, 50, 60).
- **Columna izquierda (Column Input)**: Comisión de la Plataforma (Take-Rate) (ej. 15%, 20%, 25%, 30%, 35%).
- **Celda de anclaje (Esquina superior izquierda de la matriz)**: `= [Referencia a celda de Ingreso Neto Anualizado o Semanalizado]` 

**Ejemplo de Fórmula de Beneficio Semanal:**
`=[Ingreso Neto del Conductor / Hora] * rng_HoursPerWeek`

### Formato Condicional (Conditional Formatting)
- Aplica una escala de color de 3 puntos (Rojo - Amarillo - Verde) a la tabla de datos resultante.
- Punto Medio (Amarillo): Número fijo representando el salario mínimo vital de NYC.
- De esta manera visualmente identificamos en qué nivel de Take-Rate y esfuerzo horario el conductor sobrevive económicamente o si empieza a perder dinero (Riesgo de "Churn" de conductores para la plataforma).

## 5. Limpieza y Limpieza de Textos 
Si decides hacer un VLOOKUP a datos pegados en crudo, aplica:
`=PROPER(TRIM(A2))` para nombres de zonas.
Para extraer dinámicamente datos de reportes:
`=XLOOKUP(A2, Zonas!A:A, Zonas!B:B, "No Encontrado", 0)`
