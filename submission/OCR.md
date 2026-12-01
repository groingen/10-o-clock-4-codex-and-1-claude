# Запуск распознавания показаний по фото

Используйте ветку `feature/delta-frontend`. Архив `submission/ocr-models.zip` содержит обученные веса и конфигурацию распознавания.

Из корня проекта на Linux выполните команды ниже.

```bash
python3 -m zipfile -e submission/ocr-models.zip instance
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pip install --index-url https://download.pytorch.org/whl/cpu 'torch>=2.6'
.venv/bin/python -m pip install -r ml/requirements.txt
./start.sh
```

Откройте `http://127.0.0.1:8080` и выберите роль сотрудника отделения или службы эксплуатации. На странице «Показания» выберите ресурс «Вода», затем «Считать воду по фото». Загрузите фото водосчётчика, сверьте предложенные целые кубометры с табло и сохраните показание.
