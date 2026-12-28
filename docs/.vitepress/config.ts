import { defineConfig } from 'vitepress'

declare const process: { env: Record<string, string | undefined> }

const base = process.env.VITEPRESS_BASE || '/unidock/'

const sidebar = [
  {
    text: 'Начало работы',
    items: [
      { text: 'Введение', link: '/getting-started/introduction' },
      { text: 'Быстрый старт', link: '/getting-started/quick-start' },
      { text: 'Установка и эксплуатация', link: '/getting-started/installation' },
    ],
  },
  {
    text: 'Архитектура',
    items: [
      { text: 'Обзор', link: '/architecture/overview' },
      { text: 'Стандарт структуры репозитория', link: '/architecture/repo-standard' },
      { text: 'Путь документа и изоляция', link: '/architecture/pipeline' },
      { text: 'Как разбираются документы (простыми словами)', link: '/architecture/document-analysis-guide' },
      { text: '5-уровневый каскад и движки', link: '/architecture/cascade-schemes' },
      { text: 'Предметные модули (D12)', link: '/architecture/domain-modules' },
    ],
  },
  {
    text: 'Хранение и протоколы',
    items: [
      { text: 'Хранение в PostgreSQL 19', link: '/internals/database-storage' },
      { text: 'Хранение сложных структур', link: '/internals/document-representation' },
      { text: 'Процессы и механики', link: '/internals/runtime-mechanics' },
      { text: 'Контуры обучения', link: '/internals/learning-pipeline' },
      { text: 'Математика и инварианты', link: '/internals/mathematics' },
      { text: 'Переходы G0–G17', link: '/internals/state-machine' },
      { text: 'Оценка и приёмка (D10/D15)', link: '/internals/evaluation-protocol' },
    ],
  },
  {
    text: 'Интеграция и API',
    items: [
      { text: 'Подключение хоста', link: '/integration/host-integration' },
      { text: 'API хоста (D18) и Wire v1', link: '/integration/host-api' },
      { text: 'Пакетная обработка', link: '/integration/batch' },
      { text: 'Телеметрия хоста', link: '/integration/telemetry' },
    ],
  },
  {
    text: 'Справочник',
    items: [
      { text: 'Схемы и миграции', link: '/reference/schemas' },
      { text: 'Сводка готовности', link: '/reference/readiness' },
      { text: 'Команды и tmp/', link: '/reference/commands' },
    ],
  },
]

export default defineConfig({
  lang: 'ru-RU',
  title: 'unidock',
  description: 'Автономный пакет приёма, универсального синтеза и адресуемого хранения документов в PostgreSQL 19.',
  base,
  // Existing repo docs link to files outside docs/ (backlog/, tests/, schemas/).
  // Internal links inside docs/ remain strictly validated by both VitePress and tests/check_repo.py.
  ignoreDeadLinks: [/^(\.\/)?\.\.\//],
  themeConfig: {
    siteTitle: 'unidock',
    nav: [
      { text: 'Начало', link: '/getting-started/introduction', activeMatch: '/getting-started/' },
      { text: 'Архитектура', link: '/architecture/overview', activeMatch: '/architecture/' },
      { text: 'Хранение', link: '/internals/database-storage', activeMatch: '/internals/' },
      { text: 'Интеграция', link: '/integration/host-api', activeMatch: '/integration/' },
      { text: 'Справочник', link: '/reference/schemas', activeMatch: '/reference/' },
    ],
    sidebar,
    search: { provider: 'local' },
    outline: { label: 'На этой странице', level: [2, 3] },
    docFooter: { prev: 'Назад', next: 'Далее' },
    footer: { message: 'Автономный Docker-комплект · PostgreSQL 19 UTF8 · D00–D18' },
  },
})
