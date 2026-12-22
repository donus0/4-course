# RAG по документам приёмной кампании РГУ им. А. Н. Косыгина

Курсовой проект по дисциплине «Алгоритмы глубокого обучения». Система собирает материалы [раздела «Информация для поступления»](https://rguk.ru/applicant/admission-rules/), ищет фрагменты документов и формирует ответы с указанием источников. Управление выполняется запросами к локальному REST API из терминала.

## Подготовка в Windows

Нужны Python 3.12 и LM Studio. Команды выполняются из корня проекта в PowerShell. Проверенные версии прямых и транзитивных зависимостей закреплены в `requirements.txt`. Библиотеки, исходники сайта, распознанный текст и индексы хранятся в `.rag`.

```powershell
New-Item -ItemType Directory -Force .rag/tmp, .rag/tessdata | Out-Null
$env:TEMP = (Resolve-Path .rag/tmp).Path
$env:TMP = $env:TEMP
python -m pip --disable-pip-version-check install --no-cache-dir --target .rag/deps -r requirements.txt
$env:PYTHONPATH = (Resolve-Path .rag/deps).Path
```

Для сканированных PDF загрузите языковые файлы Tesseract. PyMuPDF использует их из папки проекта.

```powershell
foreach ($lang in 'rus', 'eng') {
    $target = ".rag/tessdata/$lang.traineddata"
    curl.exe --fail --location --silent --show-error `
        "https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/main/$lang.traineddata" `
        --output "$target.part"
    if ($LASTEXITCODE) { throw "Ошибка загрузки $lang.traineddata" }
    Move-Item -Force "$target.part" $target
}
```

В LM Studio загрузите модель эмбеддингов и чат-модель в разделе **Developer** и запустите сервер на `127.0.0.1:1234`. Идентификаторы моделей можно получить так. Если включена авторизация LM Studio, передайте токен через переменную окружения `LM_STUDIO_API_TOKEN`.

```powershell
(Invoke-RestMethod 'http://127.0.0.1:1234/v1/models').data.id
```

Запустите REST API в первом терминале. Замените идентификаторы на значения из LM Studio. Модель эмбеддингов нужна для построения индекса и семантического поиска. Чат-модель нужна для `/ask`.

```powershell
$env:PYTHONPATH = (Resolve-Path .rag/deps).Path
python -m rag serve --embedding-model text-embedding-qwen3-embedding-0.6b --chat-model qwen2.5-3b-instruct
```

Если LM Studio запущен на другом компьютере, передайте его адрес и идентификатор загруженной модели. Например, для сервера, доступного по адресу Tailscale:

```powershell
python -m rag serve --lm-url http://100.x.y.z:1234/v1 --embedding-model text-embedding-qwen3-embedding-4b
```

Остановить сервис можно сочетанием Ctrl+C. Сбор, индексирование и эксперимент запускаются явным запросом.

## Сбор и индексирование

Во втором терминале задайте адрес сервиса и вспомогательную функцию для запросов.

```powershell
$rag = 'http://127.0.0.1:8765'
function Send-Rag($path, $data = @{}) {
    $json = ConvertTo-Json -Compress -Depth 10 -InputObject $data
    Invoke-RestMethod "$rag$path" -Method Post -ContentType 'application/json; charset=utf-8' -Body $json
}
```

1. Создать снимок корпуса и проверить результат. Значения `completed` и `failed` обозначают завершение задачи.

   ```powershell
   $job = Send-Rag '/corpus/download'
   Invoke-RestMethod "$rag$($job.status_url)"
   $manifest = Invoke-RestMethod "$rag/corpus/manifest"
   $manifest.statuses
   $manifest.sources | Where-Object status -In 'error', 'partial', 'empty'
   ```

2. Построить индекс по проверенному снимку. Если опубликованная ссылка не открывается или часть файла не читается, изучите реестр. Для работы по доступным материалам можно явно передать `@{allow_incomplete = $true}`.

   ```powershell
   $job = Send-Rag '/index/build'
   Invoke-RestMethod "$rag$($job.status_url)"
   ```

   Результат каждой партии эмбеддингов сохраняется в `.rag/indices/.checkpoints`. Если запрос к модели прервётся, повторите `/index/build` с тем же снимком, адресом и идентификатором модели. В статусе задачи `resumed` показывает, сколько векторов прочитано из контрольной точки. После публикации готового индекса контрольная точка удаляется.

3. Перепроверить источники и обновить индекс одной командой. Предыдущий индекс обслуживает запросы до завершения нового. Векторы неизменившихся фрагментов той же модели используются повторно.

   ```powershell
   $job = Send-Rag '/index/update'
   Invoke-RestMethod "$rag$($job.status_url)"
   Invoke-RestMethod "$rag/status"
   ```

В `/status` видны время сбора, наличие онлайн-проверки, выбранные модели и активный снимок. Сервер может вернуть HTTP 503, если LM Studio или нужная модель недоступны. Повторный запуск долгой операции во время уже выполняющейся задачи возвращает HTTP 409.

## Поиск и ответы

```powershell
$question = 'Какие экзамены указаны для специальности Реклама в колледже?'
$search = Send-Rag '/search' @{question = $question; method = 'hybrid'; limit = 5}
$search.sources | Select-Object rank, title, url

$response = Send-Rag '/ask' @{question = $question}
$response.answer
$response.sources | Where-Object rank -In $response.citations | Select-Object rank, title, url
```

Доступны `bm25`, `dense` и `hybrid`. URL для PDF включает `#page=N`. В ответе `/ask` поле `citations` содержит номера использованных фрагментов из `sources`.

## Эксперимент

В [evaluation/questions.json](evaluation/questions.json) хранятся вопросы, URL эталонных источников, страницы PDF и проверяемые признаки фрагментов. Эксперимент вычисляет Recall@5 и MRR отдельно для трёх методов. При изменении документов проверяются эталонные признаки. Если фрагмента больше нет, задача прерывается с номером вопроса.

```powershell
$job = Send-Rag '/evaluate'
Invoke-RestMethod "$rag$($job.status_url)"
(Invoke-RestMethod "$rag/evaluation").metrics
```

Корпус собирается с официальных страниц раздела и связанных материалов университета. В реестре отражаются результаты по каждому URL, включая дубли, недоступные ссылки, пустые страницы и применение OCR. Дата проверки корпуса относится к публикации на сайте. Учебный год и условия приёма остаются частью текста источника.
