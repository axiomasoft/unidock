import { defineConfig } from 'vitepress'

declare const process: { env: Record<string, string | undefined> }

const base = process.env.VITEPRESS_BASE || '/fasynthes/'

const sidebar = [
  {
    text: 'Начало работы',
    items: [
      { text: 'Введение', link: '/getting-started/introduction' },
      { text: 'Быстрый старт', link: '/getting-started/quick-start' },
      { text: 'Установка и эксплуатация', link: '/installation' },
    ],
  },
  {
    text: 'Как это работает',
    items: [
      { text: 'Архитектура', link: '/architecture' },
      { text: 'Путь документа и изоляция', link: '/concepts/pipeline' },
      { text: '5-уровневый каскад и движки', link: '/concepts/cascade-schemes' },
      { text: 'Предметные модули (D12)', link: '/concepts/domain-modules' },
    ],
  },
  {
    text: 'Хранение и математика',
    items: [
      { text: 'Хранение в PostgreSQL 19', link: '/internals/database-storage' },
      { text: 'Математика и инварианты', link: '/internals/mathematics' },
    ],
  },
  {
    text: 'Интеграция и API',
    items: [
      { text: 'Подключение хоста', link: '/host-integration' },
      { text: 'API хоста (D18)', link: '/host-api' },
      { text: 'Пакетная обработка', link: '/batch' },
    ],
  },
  {
    text: 'Справочник',
    items: [
      { text: 'Схемы и миграции', link: '/schemas' },
      { text: 'Телеметрия хоста', link: '/telemetry' },
      { text: 'Сводка готовности', link: '/readiness' },
      { text: 'Команды и tmp/', link: '/commands' },
    ],
  },
]

export default defineConfig({
  lang: 'ru-RU',
  title: 'fasynthes',
  description: 'Автономный пакет приёма, универсального синтеза и адресуемого хранения документов в PostgreSQL 19.',
  base,
  // Existing repo docs link to files outside docs/ (DECISIONS.md, plan/, tests/, schemas/).
  // Internal links inside docs/ remain strictly validated by both VitePress and tests/check_repo.py.
  ignoreDeadLinks: [/^(\.\/)?\.\.\//],
  themeConfig: {
    siteTitle: 'fasynthes',
    nav: [
      { text: 'Начало', link: '/getting-started/introduction', activeMatch: '/(getting-started|installation)/' },
      { text: 'Архитектура', link: '/architecture', activeMatch: '/(architecture|concepts)/' },
      { text: 'База и математика', link: '/internals/database-storage', activeMatch: '/internals/' },
      { text: 'API', link: '/host-api', activeMatch: '/(host-integration|host-api|batch)/' },
      { text: 'Справочник', link: '/schemas', activeMatch: '/(schemas|commands)/' },
    ],
    sidebar,
    search: { provider: 'local' },
    outline: { label: 'На этой странице', level: [2, 3] },
    docFooter: { prev: 'Назад', next: 'Далее' },
    footer: { message: 'Автономный Docker-комплект · PostgreSQL 19 UTF8 · D00–D18' },
  },
})
