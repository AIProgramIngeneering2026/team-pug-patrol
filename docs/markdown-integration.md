# Внешнее преобразование Markdown в HTML

`convert_format` передаёт содержимое файла `.md` в
[GitHub Markdown API](https://docs.github.com/en/rest/markdown/markdown#render-a-markdown-document-in-raw-mode)
через `POST /markdown/raw` с типом `text/plain`. Адрес задаётся при запуске
сервиса. Для успешного преобразования ожидается HTTP 200 и один заголовок
`Content-Type: text/html`. Параметры заголовка разрешены. Тело должно быть
фрагментом UTF-8 с хотя бы одним HTML-элементом. При нарушении Job сохраняется
как `failed` без результата, API возвращает `502 MARKDOWN_RESPONSE_INVALID`.

## Регрессия содержимого

```gherkin
Feature: Внешнее преобразование Markdown

  Scenario: Поставщик объявляет HTML, но присылает обычный текст
    Given fake возвращает HTTP 200 и Content-Type text/html
    And тело ответа содержит "Provider error: rendering failed"
    When клиент создаёт Job для преобразования Markdown в HTML
    Then API возвращает 502 с кодом MARKDOWN_RESPONSE_INVALID
    And Job имеет состояние failed без результата
```

Команда проверки:

```powershell
python -B -m unittest tests.test_markdown.MarkdownTests.test_conversion_with_plain_text_labeled_html_fails_without_result
```

| Прогон | Что произошло |
|---|---|
| Проверка содержимого временно убрана из адаптера | API вернул 201. Тест упал с `AssertionError: 201 != 502`. |
| Проверка содержимого включена | API вернул 502. Сохранённый Job имеет состояние `failed` без результата. Один тест прошёл. |
