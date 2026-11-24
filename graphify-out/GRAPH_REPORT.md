# Graph Report - хакатон от почты  (2026-11-25)

## Corpus Check
- 10 files · ~5,676 words
- Verdict: corpus is large enough that graph structure adds value.

## Summary
- 152 nodes · 379 edges · 9 communities
- Extraction: 96% EXTRACTED · 4% INFERRED · 0% AMBIGUOUS · INFERRED: 16 edges (avg confidence: 0.88)
- Token cost: 0 input · 0 output
- Проверка исходной выгрузки обнаружила 61 ребро с недостающим исходным узлом или целью и 5 пар с несколькими типами связей. Некоторые связи агрегированы в простом графе.

## Community Hubs (Navigation)
- Требования и референсы
- Модули приложения
- Модули приложения · 20 узлов
- HTTP и права доступа
- Проверки сценариев
- HTTP и права доступа · 14 узлов
- Интерфейс и диаграммы
- HTTP и права доступа · 9 узлов
- HTTP и права доступа · 3 узлов

## God Nodes (most connected - your core abstractions)
1. `create_app()` - 42 edges
2. `InputError` - 20 edges
3. `get_db()` - 17 edges
4. `site_scope()` - 14 edges
5. `query_options()` - 14 edges
6. `edit_site()` - 13 edges
7. `settings()` - 13 edges
8. `work_new()` - 12 edges
9. `Веб-сервис энергоконтроля` - 12 edges
10. `readings()` - 11 edges

## Surprising Connections (you probably didn't know these)
- `query_options()` --uses--> `InputError`  [INFERRED]
  server/app.py → server/imports.py
- `create_app()` --indirect_call--> `close_db()`  [INFERRED]
  server/app.py → server/db.py
- `Календарь и напоминания` --implements--> `S06 Работы`  [INFERRED]
  replica/architecture.md → replica/recon.md
- `Накопительные показания на конец месяца` --conceptually_related_to--> `Накопительное показание`  [INFERRED]
  replica/architecture.md → replica/recon.md
- `Расчёт показателей и аномалий` --implements--> `Объяснение аномалии`  [INFERRED]
  replica/architecture.md → replica/recon.md

## Import Cycles
- None detected.

## Hyperedges (group relationships)
- **Выявление перерасхода и выполнение работы** — replica_recon_cumulative_reading, replica_recon_excess_consumption, replica_recon_anomaly_explanation, replica_recon_maintenance_recommendation [EXTRACTED 1.00]

## Communities (9 total, 0 thin omitted)

### Community 0 - "Требования и референсы"
Cohesion: 0.07
Nodes (35): Тариф, действующий в расчётном месяце, Точность тарифа и начисления, Калибровка генератора открытыми данными, Накопительные показания на конец месяца, Роли демонстрационных аккаунтов, Выгрузка с серверной проверкой прав, Начальное показание как база, Серверный фронтенд (+27 more)

### Community 1 - "Модули приложения"
Cohesion: 0.13
Nodes (9): can(), defaults(), month_label(), number(), close_db(), connect(), init_db(), months_between() (+1 more)

### Community 2 - "Модули приложения · 20 узлов"
Cohesion: 0.16
Nodes (7): calibrate(), seasonal_shape(), source_rows(), reading_template(), spreadsheet_response(), imported_rows(), _records()

### Community 3 - "HTTP и права доступа"
Cohesion: 0.27
Nodes (17): catalog(), analytics(), api_analytics(), api_sites(), api_works(), export(), home(), readings() (+9 more)

### Community 4 - "Проверки сценариев"
Cohesion: 0.25
Nodes (8): shift_month(), save_readings(), cents(), comparison_month(), month_usage(), summary(), evaluate(), EnergyAppTest

### Community 5 - "HTTP и права доступа · 14 узлов"
Cohesion: 0.38
Nodes (13): edit_site(), new_asset(), settings(), work_new(), entity(), require_permission(), save_photo(), mutation() (+5 more)

### Community 6 - "Интерфейс и диаграммы"
Cohesion: 0.25
Nodes (8): addSVG(), assetChoice, catalogChoice, drawChart(), formatter, roleMenu, shortMonth, siteChoice

### Community 7 - "HTTP и права доступа · 9 узлов"
Cohesion: 0.25
Nodes (3): create_app(), as_month(), parse_reading()

### Community 8 - "HTTP и права доступа · 3 узлов"
Cohesion: 0.67
Nodes (3): photo(), work_state(), visible_site()

## Knowledge Gaps
- **14 isolated node(s):** `Интерфейс Почты России`, `Бриф трека`, `S02 Отделения`, `S03 Карточка отделения`, `Настраиваемое поле карточки` (+9 more)
  These have ≤1 connection - possible missing edges or undocumented components. (Counts symbols only; 37 node(s) total have ≤1 connection when file, concept and rationale nodes are included.)

## Suggested Questions
_Questions this graph is uniquely positioned to answer:_

- **Why does `create_app()` connect `HTTP и права доступа · 9 узлов` to `Модули приложения`, `Модули приложения · 20 узлов`, `HTTP и права доступа`, `Проверки сценариев`, `HTTP и права доступа · 14 узлов`, `HTTP и права доступа · 3 узлов`?**
  _High betweenness centrality (0.142) - this node is a cross-community bridge._
- **What connects `Интерфейс Почты России`, `Бриф трека`, `S02 Отделения` to the rest of the system?**
  _14 weakly-connected nodes found - possible documentation gaps or missing edges._
- **Should `Требования и референсы` be split into smaller, more focused modules?**
  _Cohesion score 0.06507936507936508 - nodes in this community are weakly interconnected._
- **Why does `EnergyAppTest` connect `Проверки сценариев` to `Модули приложения`?**
  _High betweenness centrality (0.037) - this node is a cross-community bridge._
- **Should `Модули приложения` be split into smaller, more focused modules?**
  _Cohesion score 0.13105413105413105 - nodes in this community are weakly interconnected._

Граф охватывает исходный код Python и JavaScript и два документа Replica. Учёт токенов семантического агента не доступен в этом сеансе. Нулевые поля в выгрузке означают отсутствие учёта, а не показатель потребления.
