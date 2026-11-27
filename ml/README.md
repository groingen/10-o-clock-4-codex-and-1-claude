# Распознавание показаний водосчётчиков

## Подготовка данных

Из корня репозитория установи зависимости в отдельное окружение. Команда установки PyTorch ниже предназначена для Linux с CPU.

```bash
python3 -m venv ml/.venv
ml/.venv/bin/python -m pip install --index-url https://download.pytorch.org/whl/cpu "torch>=2.6"
ml/.venv/bin/python -m pip install -r ml/requirements.txt
```

Затем запусти подготовку датасета `WaterMeters`.

```bash
ml/.venv/bin/python ml/prepare.py ~/Downloads/water-meters/WaterMeters
```

По умолчанию результат появится в `ml/outputs/prepared/`. Для пробного запуска укажи `--limit 20 --seed 42 --output ml/outputs/pilot`. Выбирай новую папку для каждого запуска, чтобы сохранить предыдущую проверку.

`crops/` содержит вырезанные табло. Скрипт применяет ориентацию EXIF перед обрезкой и выравнивает наклон по длинной оси полигона. `review.tsv` связывает каждое табло с исходным фото, показанием в м³ и черновой строкой цифр для формата с пятью целыми и тремя дробными разрядами.

Для каждого табло проверь, что оно содержит восемь читаемых цифр и показание совпадает с фото. Запиши проверенную строку в `digits` с ведущими нулями, поставь `status=accepted` и укажи `rotate_180=1`, если для чтения табло нужно перевернуть. Для правильно ориентированного табло поставь `rotate_180=0`. Нечитаемый снимок, другое число разрядов или спорную метку отметь как `rejected`. Непроверенные строки имеют статус `pending`. Проверенные табло, зарезервированные для отдельной оценки, получают статус `heldout`.

Когда проверка завершится, выгрузи подтверждённые пары в `labels.jsonl`.

```bash
ml/.venv/bin/python ml/export_labels.py ml/outputs/prepared
```

Каждая строка в `labels.jsonl` хранит относительный путь к табло, точную строку цифр, признак поворота на 180° и имя исходного фото.

## Загрузка картинок и меток

Проверь первый батч подтверждённых пар.

```bash
ml/.venv/bin/python -m ml.dataset ml/outputs/prepared/labels.jsonl --batch-size 16
```

`MeterDataset` применяет `rotate_180`, переводит фото в оттенки серого и масштабирует его до высоты 48 пикселей с сохранением пропорций. `collate_meter_batch` дополняет узкие табло справа белыми пикселями и сохраняет фактическую ширину каждого. Цифры кодируются числами от 0 до 9 и объединяются в один вектор. Длины меток позволяют CTC восстановить границы отдельных строк.

## Проверочное обучение CRNN

Следующая команда обучает модель на одном батче подтверждённых пар. Возьми небольшой манифест до 32 примеров и укажи новый путь для весов.

```bash
ml/.venv/bin/python -m ml.train ml/outputs/prepared/labels.jsonl \
  --output ml/outputs/overfit/crnn.pt
```

CNN уменьшает ширину изображения в восемь раз. Каждый столбец карты признаков становится одним шагом для двунаправленной LSTM. Для каждого шага модель выдаёт логарифмы вероятностей для цифр `0–9` и служебного символа `blank`. Длины последовательностей вычисляются из ширины исходных табло в батче. LSTM и CTC используют эти длины, чтобы учитывать только полезные шаги.

Скрипт сравнивает распознанные строки с метками после каждых десяти эпох и останавливается, когда совпали все показания. Он сохраняет веса, номер эпохи и число совпадений. Проверка измеряет способность модели выучить учебные примеры. Качество на новых снимках оценивается отдельно на тестовой выборке.

## Первая проверка на отложенной выборке

Перед расширением разметки сохрани копию манифеста, который использовался для проверочного обучения. При разбиении передай эту копию через `--prior-train`. Скрипт оставит эти примеры в обучении. Он также сравнивает упрощённые отпечатки исходных фото, чтобы близкие копии, включая повёрнутые на 180°, оказались в одной части. В исходных данных нет идентификаторов физических счётчиков, поэтому проверка отделяет фотографии по их содержимому.

```bash
ml/.venv/bin/python -m ml.split ml/outputs/prepared/labels.jsonl \
  --photos ~/Downloads/water-meters/WaterMeters/images \
  --prior-train ml/outputs/overfit/labels.jsonl \
  --output ml/outputs/first-split

ml/.venv/bin/python -m ml.train_split ml/outputs/prepared \
  --split ml/outputs/first-split --output ml/outputs/first-evaluation
```

Модель обучается на `train`. Чекпойнт выбирается по числу полных совпадений на `val`. При равенстве учитываются ошибки в отдельных символах и значение CTC loss. После выбора скрипт один раз проверяет лучшие веса на `test` и сохраняет `best.pt`, `metrics.json` и `test_predictions.jsonl`. Для каждой строки фиксируется редакционное расстояние. Оно считает, сколько цифр нужно вставить, удалить или заменить, чтобы получить правильное показание.

## Сравнение после расширения разметки

После проверки новых табло заново выгрузи `labels.jsonl` через `export_labels.py`. Используй `--extend`, чтобы новые снимки шли в обучение и прежние выборки для оценки сохранялись. Если новое фото похоже на снимок из `val` или `test`, оно попадёт в `excluded.jsonl`.

```bash
ml/.venv/bin/python -m ml.split ml/outputs/prepared/labels.jsonl \
  --photos ~/Downloads/water-meters/WaterMeters/images \
  --extend ml/outputs/first-split --output ml/outputs/expanded-split

ml/.venv/bin/python -m ml.train_split ml/outputs/prepared \
  --split ml/outputs/expanded-split --output ml/outputs/expanded-evaluation \
  --max-steps 640 --validation-only
```

В первом запуске было 160 эпох по четыре батча, всего 640 шагов оптимизатора. При расширении число батчей за эпоху растёт. Ограничение `--max-steps` позволяет выполнить сравнение с одинаковым бюджетом обновлений, а `--validation-only` сохраняет прежний тест для отдельной оценки.

## Предобучение на синтетических табло

Генератор рисует восемь разрядов, меняет шрифт, светлый и тёмный фон, положение барабанов, яркость, наклон и размытие. Цифры для каждого изображения известны при генерации. Синтетическая валидация содержит другие строки цифр. Для дополнительных шрифтов передай `--font` с путём к файлу TTF или OTF.

```bash
ml/.venv/bin/python -m ml.synthetic ml/outputs/synthetic
ml/.venv/bin/python -m ml.train_split ml/outputs/synthetic \
  --split ml/outputs/synthetic --output ml/outputs/synthetic-pretrain \
  --epochs 14 --batch-size 32 --learning-rate 0.002 --validation-only

ml/.venv/bin/python -m ml.train_split ml/outputs/prepared \
  --split ml/outputs/expanded-split --output ml/outputs/synthetic-finetune \
  --initial-weights ml/outputs/synthetic-pretrain/best.pt \
  --epochs 100 --learning-rate 0.0003 --validation-only
```

Последний запуск начинает с обученных весов и измеряет качество на прежних реальных табло до первого обновления. В процессе дообучения веса меняются по реальным снимкам из `train`. В `metrics.json` сохраняются результаты до и после дообучения.

## Чтение показаний из восьми цифр

Для стандартного табло с пятью целыми и тремя дробными разрядами `--decoder fixed` ищет наиболее вероятную полную строку. Он учитывает вероятности альтернативных цифр и сохраняет ведущие нули. Опция `--augment` слегка меняет наклон, ширину, яркость и резкость учебных изображений.

```bash
ml/.venv/bin/python -m ml.train_split ml/outputs/prepared \
  --split ml/outputs/more-real-split --output ml/outputs/exact-finetune \
  --initial-weights ml/outputs/more-real-evaluation/best.pt \
  --augment --decoder fixed --epochs 35 --learning-rate 0.0003 --validation-only
```

`select_agreements.py` может добавить к обучению фотографии с исходными метками, если оба чекпойнта читают полную строку в одной и той же ориентации. Список таких примеров сохраняется отдельно. Перед расширением обучающей выборки зарезервируй контрольные снимки со статусом `heldout` и передай их манифест в проверку, чтобы исключить близкие копии.

```bash
ml/.venv/bin/python -m ml.select_agreements ml/outputs/prepared \
  --photos ~/Downloads/water-meters/WaterMeters/images \
  --heldout ml/outputs/exact-audit/test.jsonl \
  --weights ml/outputs/more-real-evaluation/best.pt ml/outputs/exact-finetune/best.pt \
  --output ml/outputs/exact-agreements

ml/.venv/bin/python -m ml.evaluate_readings ml/outputs/exact-audit/test.jsonl \
  --prepared ml/outputs/prepared --weights ml/outputs/exact-finetune/best.pt \
  --output ml/outputs/exact-audit/report.json
```

Отчёт сравнивает два декодера на одних весах. `agreement` показывает точность и охват поднабора, где оба декодера выдали одну и ту же полную строку.

## Классификация по разрядам

`ml.position_ocr` читает горизонтальное табло из восьми разрядов. Модель сохраняет цветовой контраст красных цифр, смотрит на восемь перекрывающихся областей изображения и обучается по метке каждого разряда.

```bash
ml/.venv/bin/python -m ml.position_ocr train \
  --prepared ml/outputs/prepared \
  --train ml/outputs/position-ocr/data/train.jsonl \
  --validation ml/outputs/position-ocr/data/val.jsonl \
  --output ml/outputs/position-ocr/first-reproduction --epochs 72 --seed 42

ml/.venv/bin/python -m ml.position_ocr train \
  --prepared ml/outputs/prepared \
  --train ml/outputs/position-ocr/data/train-expanded.jsonl \
  --validation ml/outputs/position-ocr/data/val.jsonl \
  --output ml/outputs/position-ocr/expanded-reproduction --epochs 68 --seed 73
```

Лучший результат на валидации получен с двумя моделями и `--shift-views`. Этот режим усредняет вероятности цифр на исходном табло и на четырёх слегка сдвинутых версиях. Команды ниже используют сохранённые веса эксперимента.

```bash
ml/.venv/bin/python -m ml.position_ocr predict ml/outputs/prepared/crops/0437.png \
  --weights ml/outputs/position-ocr/first/best.pt ml/outputs/position-ocr/expanded/best.pt \
  --shift-views

ml/.venv/bin/python -m ml.position_ocr evaluate \
  --prepared ml/outputs/prepared --manifest ml/outputs/position-ocr/data/fresh.jsonl \
  --weights ml/outputs/position-ocr/first/best.pt ml/outputs/position-ocr/expanded/best.pt \
  --shift-views --output ml/outputs/position-ocr/verification.json
```

Для перевёрнутого табло передай `--rotate-180` в команду `predict`. При проверке скрипт использует ориентацию из манифеста и сохраняет число полных совпадений, ошибки по разрядам и все распознанные строки.

В эксперименте `train.jsonl` содержит 401 фото, а `train-expanded.jsonl` — 564. В `val.jsonl` вошли 12 предыдущих валидационных кадров и 32 кадра из разобранной проверки. Снимки в `fresh.jsonl` были сверены отдельно и имеют статус `heldout` в `review.tsv`. На них оценивается чтение уже вырезанного табло с известной ориентацией.

На 55 отложенных снимках прежний CRNN дал 13 точных показаний, CRNN после дообучения на 401 фото — 27, одна модель по разрядам — 33, две модели с усреднением — 42. Ответы и ошибки отдельных разрядов собраны в `ml/outputs/position-ocr/fresh-comparison.json`.

## Чтение дробной части крупным планом

В `ml.position_ocr train` режим `--fraction-only` обучает модель читать три дробных разряда по правой половине табло. Параметр `--fraction-weight` повышает вес ошибки в двух последних разрядах, а `--initial-weights` позволяет начать с готового чекпойнта. Настройки каждого запуска сохраняются в `validation.json` рядом с весами.

Добавлено 266 реальных кадров. В новом разбиении `ml/outputs/precision-ocr/data/` есть 830 учебных, 99 валидационных и 78 тестовых табло. Команда `ml.precision_ocr select` подбирает веса смешивания прогнозов и порог ручной проверки по валидации. На тесте используется сохранённый файл `reader.json`.

```bash
ml/.venv/bin/python -m ml.precision_ocr predict ml/outputs/prepared/crops/0437.png \
  --recipe ml/outputs/precision-ocr/reader.json

ml/.venv/bin/python -m ml.precision_ocr evaluate \
  --prepared ml/outputs/prepared --manifest ml/outputs/precision-ocr/data/test.jsonl \
  --recipe ml/outputs/precision-ocr/reader.json --output ml/outputs/precision-ocr/verification.json
```

`predict` возвращает восемь цифр и флаг `review_required`. Для перевёрнутого табло добавь `--rotate-180`. `confidence` — наименьшая из оценок выбранных цифр. Показания ниже порога требуют ручной сверки.

В тесте на 78 отложенных табло полное совпадение выросло с 51 до 53, число ошибок в цифрах снизилось с 47 до 37. Выше порога оказались 29 ответов, все 29 совпали с разметкой. Полное сравнение хранится в `ml/outputs/precision-ocr/comparison.json`.

Тесты запускаются из корня проекта.

```bash
ml/.venv/bin/python -m unittest discover -s ml/tests -v
```

## Распознавание целых кубометров

Из корня проекта запусти распознавание горизонтального восьмизначного табло. Для перевёрнутого изображения добавь `--rotate-180`.

```bash
ml/.venv/bin/python -m ml.wheel_reader predict ml/outputs/prepared/crops/0437.png \
  --recipe ml/outputs/wheels/reader.json
```

Конфигурация объединяет предыдущий распознаватель, сеть с обучаемым выравниванием и общим классификатором барабанов, а также сеть с переносом весов SqueezeNet 1.1. Поле `reading` содержит пять цифр до запятой с ведущими нулями. Показание `00028,411` возвращается как `00028`, то есть 28 м³. Для снятия флага `review_required` оба распознавателя должны согласиться по этим пяти цифрам и пройти свои пороги уверенности.

На 87 отложенных табло целые кубометры распознаны точно в 82 случаях. Все 71 показание, прошедшее без ручной сверки, совпало с разметкой. Отчёт сохранён в `ml/outputs/wheels/whole-m3-audit.json`.

Для обучения общего классификатора использовались `ml.wheel_ocr`, 85 эпох и seed 912. Для сети с переносом весов — 42 эпохи, seed 361 и параметр `--backbone` с файлом squeezenet1_1-b8a52dc0.pth из каталога моделей PyTorch. Обе модели использовали 830 учебных и 99 валидационных табло из `ml/outputs/precision-ocr/data/`.

На ранее использованных 78 снимках точность выросла с 53 до 62 полных совпадений. На отдельно отобранных 87 читаемых табло из того же датасета она выросла с 65 до 66. Правило ручной сверки ужесточили после первого просмотра результатов и повторно проверили на тех же наборах. Без ручной сверки прошло 28 и 35 показаний соответственно, все совпали с метками. Сравнение по каждому кадру сохранено в `ml/outputs/wheels/comparison.json`.

## Распознавание исходной фотографии

`ml.photo_reader` принимает полную фотографию счётчика, находит и выравнивает табло, проверяет оба направления чтения и возвращает целые кубометры. Для обучения поиска и уточнения границ использованы 830 фотографий, для выбора конфигурации — отдельные 99.

```bash
ml/.venv/bin/python -m ml.photo_reader predict /path/to/photo.jpg \
  --detector ml/outputs/full-photo/detector/best.pt \
  --refiner ml/outputs/full-photo/refiner/best.pt --crop-views 3 --include-initial-crop \
  --reader ml/outputs/full-photo/adapted/recipe-mixed.json \
  --feedback-store ml/outputs/full-photo/feedback
```

Команда `evaluate` принимает `--dataset`, `--manifest` и `--output` вместо пути к одной фотографии. Для проверки использованы манифесты `ml/outputs/wheels/audit.jsonl` и `ml/outputs/precision-ocr/data/test.jsonl`. Размеченные границы табло участвуют в расчёте перекрытия, а показания из манифестов — в проверке точности. В `ml/outputs/full-photo/comparison.json` каждому результату на полном фото соответствует результат на заранее вырезанном табло.

OCR предлагает значение для ввода. Флаг `review_required` всегда имеет значение `true`. Сотрудник сверяет число с фотографией, при необходимости исправляет его и подтверждает сохранение. Флаг `low_confidence` выделяет ответы, которым нужно уделить особое внимание.

До адаптации OCR на полных фотографиях правильно прочитал 73 из 87 показаний на первой выборке и 67 из 78 на второй. Две модели дообучили на автоматически вырезанных табло с 830 учебных снимков с помощью `ml.photo_finetune prepare` и `ml.photo_finetune train`. Итоговая конфигурация объединяет прежние и дообученные модели и добавляет обрезку по исходным границам детектора.

Точность на прежних 165 полных фотографиях выросла с 140 до 154 верных показаний. На дополнительных 79 отложенных фотографиях с вручную сверенной целой частью результат вырос с 67 до 72. Для обеих проверок действует обязательная сверка сотрудником. Парные результаты сохранены в `ml/outputs/full-photo/adapted/comparison.json`.

## Дообучение на подтверждённых показаниях

После ручной сверки передай исходное фото и целые кубометры. Если у счётчика есть постоянный идентификатор, передай его через `--meter-id`, чтобы фото одного прибора попали в одну выборку. Повторная сверка той же фотографии обновляет её подтверждённое показание.

```bash
ml/.venv/bin/python -m ml.photo_feedback confirm /path/to/photo.jpg 123 --meter-id branch-17-water
```

Для разового дообучения запусти `ml/.venv/bin/python -m ml.photo_feedback update`. Для проверки новых подтверждений раз в час оставь открытым процесс ниже.

```bash
ml/.venv/bin/python -m ml.photo_feedback update --every-minutes 60
```

Фото, метки и результаты запусков хранятся локально в `ml/outputs/full-photo/feedback/`. Дообучение запускается по новым подтверждениям. Кандидат дообучается на новых и прежних примерах. Он становится рабочей версией, если читает больше целых показаний на отложенных подтверждённых фото и сохраняет точность на контрольных фотографиях датасета. До появления отложенных подтверждений обученные веса сохраняются как кандидат. `--feedback-store` в команде распознавания подхватывает опубликованные веса при следующем запуске.

Команды работают с локальным модулем OCR. Для передачи обратной связи из веб-формы понадобится вызов `record_feedback` после подтверждения сотрудником.
