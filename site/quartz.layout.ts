import { PageLayout, SharedLayout } from "./quartz/cfg"
import * as Component from "./quartz/components"

const explorerSortFn = (a: any, b: any) => {
  const folderOrder: Record<string, number> = {
    topics: 0,
    archive: 1,
    daily: 2,
  }
  if (a.isFolder && b.isFolder) {
    const ra = folderOrder[a.slugSegment] ?? 99
    const rb = folderOrder[b.slugSegment] ?? 99
    if (ra !== rb) return ra - rb
    return a.displayName.localeCompare(b.displayName, "zh-CN", { numeric: true })
  }
  if (a.isFolder !== b.isFolder) {
    return a.isFolder ? -1 : 1
  }
  // Sort archive years & daily months newest-first
  if (/^\d{4}(-\d{2})?$/.test(a.slugSegment) && /^\d{4}(-\d{2})?$/.test(b.slugSegment)) {
    return b.slugSegment.localeCompare(a.slugSegment)
  }
  return a.displayName.localeCompare(b.displayName, "zh-CN", { numeric: true })
}

// components shared across all pages
export const sharedPageComponents: SharedLayout = {
  head: Component.Head(),
  header: [],
  afterBody: [],
  footer: Component.Footer({
    links: {
      "原始内容版权归 tombkeeper 所有": "https://weibo.com/u/1401527553",
      "数据归档致敬 tombkeeper.io": "https://tombkeeper.io/",
      "仓库源码": "https://github.com/luckyscript/tk-knowledge-skill",
    },
  }),
}

// components for pages that display a single page (e.g. a single note)
export const defaultContentPageLayout: PageLayout = {
  beforeBody: [
    Component.ConditionalRender({
      component: Component.Breadcrumbs(),
      condition: (page) => page.fileData.slug !== "index",
    }),
    Component.ArticleTitle(),
    Component.ContentMeta(),
    Component.TagList(),
  ],
  left: [
    Component.PageTitle(),
    Component.MobileOnly(Component.Spacer()),
    Component.Flex({
      components: [
        {
          Component: Component.Search(),
          grow: true,
        },
        { Component: Component.Darkmode() },
        { Component: Component.ReaderMode() },
      ],
    }),
    Component.Explorer({
      title: "目录导航",
      folderDefaultState: "collapsed",
      folderClickBehavior: "link",
      useSavedState: true,
      sortFn: explorerSortFn,
    }),
  ],
  right: [
    Component.Graph({
      localGraph: {
        drag: true,
        zoom: true,
        depth: 1,
        scale: 1.15,
        repelForce: 0.7,
        centerForce: 0.3,
        linkDistance: 45,
        fontSize: 0.65,
        opacityScale: 1,
        showTags: false,
        removeTags: [],
        focusOnHover: true,
      },
      globalGraph: {
        drag: true,
        zoom: true,
        depth: -1,
        scale: 0.95,
        repelForce: 0.9,
        centerForce: 0.25,
        linkDistance: 60,
        fontSize: 0.65,
        opacityScale: 1,
        showTags: false,
        removeTags: [],
        focusOnHover: true,
        enableRadial: true,
      },
    }),
    Component.DesktopOnly(Component.TableOfContents()),
    Component.Backlinks(),
  ],
}

// components for pages that display lists of pages (e.g. tags or folders)
export const defaultListPageLayout: PageLayout = {
  beforeBody: [Component.Breadcrumbs(), Component.ArticleTitle(), Component.ContentMeta()],
  left: [
    Component.PageTitle(),
    Component.MobileOnly(Component.Spacer()),
    Component.Flex({
      components: [
        {
          Component: Component.Search(),
          grow: true,
        },
        { Component: Component.Darkmode() },
      ],
    }),
    Component.Explorer({
      title: "目录导航",
      folderDefaultState: "collapsed",
      folderClickBehavior: "link",
      useSavedState: true,
      sortFn: explorerSortFn,
    }),
  ],
  right: [],
}
